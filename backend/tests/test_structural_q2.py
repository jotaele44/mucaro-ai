"""Q2 structural cleanup: run-event streams hold no worker thread; single records are read by key;
the conversation and answer-run lists can be paged without changing the unpaged responses."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

import anyio.to_thread
import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app import db, work_runs
from backend.app.conversations import DEFAULT_TITLE, create_conversation, get_conversation, list_conversations
from backend.app.db import list_payloads, upsert_payload
from backend.app.main import create_app
from backend.app.work_runs import astream_run_events, list_run_events, stop_run, stream_run_events, submit_message
from backend.tests.test_api import make_settings


@pytest.fixture(autouse=True)
def inline_execution():
    work_runs.set_execution_mode("inline")
    yield
    work_runs.set_execution_mode("thread")


@pytest.fixture()
def cfg(tmp_path: Path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    db.init_db(settings.sqlite_path)
    return settings


def _idle_run(cfg) -> dict:
    """A run waiting on a tool approval: not terminal, so a stream on it stays open."""
    conversation = create_conversation("Streams", cfg)["conversation_id"]
    run = submit_message(conversation, "/status", cfg=cfg)["run"]
    assert run["state"] == "AWAITING_APPROVAL"
    return run


async def _collect(agen) -> list[str]:
    return [block async for block in agen]


# --- event streams ------------------------------------------------------------------------


def test_open_event_streams_do_not_starve_other_requests(cfg) -> None:
    """Five streams stay open on an idle run while the worker-thread limit is 2. A stream that waits inside a
    worker thread would take both threads, and the sync /work-runs request could not run until the streams
    end. Each request has a deadline, so a regression fails instead of hanging."""
    app = create_app(cfg)
    run = _idle_run(cfg)
    path = f"/work-runs/{run['run_id']}/events/stream"

    async def open_stream(first_chunk: asyncio.Event, disconnect: asyncio.Event) -> None:
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"host", b"127.0.0.1")], "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 80),
        }
        sent_request = False

        async def receive():
            nonlocal sent_request
            if not sent_request:
                sent_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first_chunk.set()

        await app(scope, receive, send)

    async def scenario() -> tuple[int, int]:
        anyio.to_thread.current_default_thread_limiter().total_tokens = 2
        disconnect = asyncio.Event()
        firsts = [asyncio.Event() for _ in range(5)]
        streams = [asyncio.create_task(open_stream(first, disconnect)) for first in firsts]
        try:
            await asyncio.wait_for(asyncio.gather(*(first.wait() for first in firsts)), timeout=5)
            await asyncio.sleep(0.5)  # every stream is now waiting for a new event
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                health = await asyncio.wait_for(client.get("/health"), timeout=5)
                listed = await asyncio.wait_for(client.get("/work-runs"), timeout=5)
            return health.status_code, listed.status_code
        finally:
            disconnect.set()
            await asyncio.to_thread(stop_run, run["run_id"], cfg=cfg)
            await asyncio.wait_for(asyncio.gather(*streams, return_exceptions=True), timeout=10)

    assert asyncio.run(scenario()) == (200, 200)


def test_async_stream_output_matches_the_sync_stream(cfg) -> None:
    run = _idle_run(cfg)
    run_id = run["run_id"]
    total = len(list_run_events(run_id, cfg=cfg))
    # Timeout path on a live run: replayed events, then the timeout block.
    for after in (0, 1, total):
        sync_blocks = list(stream_run_events(run_id, after, cfg, max_seconds=0))
        async_blocks = asyncio.run(_collect(astream_run_events(run_id, after, cfg, max_seconds=0)))
        assert async_blocks == sync_blocks
        assert async_blocks[-1].startswith("event: timeout")
    stop_run(run_id, cfg=cfg)
    # End path on a finished run, from several resume points.
    total = len(list_run_events(run_id, cfg=cfg))
    for after in (0, 2, total - 1, total):
        sync_blocks = list(stream_run_events(run_id, after, cfg))
        async_blocks = asyncio.run(_collect(astream_run_events(run_id, after, cfg)))
        assert async_blocks == sync_blocks
        assert async_blocks[-1].startswith("event: end")


def test_async_stream_sends_keep_alives_while_idle(cfg) -> None:
    run = _idle_run(cfg)
    total = len(list_run_events(run["run_id"], cfg=cfg))
    blocks = asyncio.run(
        _collect(astream_run_events(run["run_id"], total, cfg, poll_seconds=0.02, heartbeat_seconds=0, max_seconds=0.3))
    )
    assert ": keep-alive\n\n" in blocks
    assert blocks[-1].startswith("event: timeout")


def test_async_stream_wakes_on_a_commit_from_another_thread(cfg) -> None:
    run = _idle_run(cfg)
    last_seq = list_run_events(run["run_id"], cfg=cfg)[-1]["seq"]

    async def scenario() -> tuple[list[str], float]:
        received: list[tuple[str, float]] = []

        async def follow() -> None:
            async for block in astream_run_events(run["run_id"], last_seq, cfg, poll_seconds=30):
                received.append((block, time.monotonic()))

        task = asyncio.create_task(follow())
        await asyncio.sleep(0.3)  # let the stream reach its wait
        emitted_at = time.monotonic()
        await asyncio.to_thread(
            work_runs._emit_only, run["run_id"], cfg, "warning", {"status": "WARN_TEST", "category": "INPUT_INVALID"}
        )
        while not received and time.monotonic() - emitted_at < 5:
            await asyncio.sleep(0.01)
        latency = received[0][1] - emitted_at if received else 99.0
        await asyncio.to_thread(stop_run, run["run_id"], cfg=cfg)
        await asyncio.wait_for(task, timeout=5)
        return [block for block, _ in received], latency

    blocks, latency = asyncio.run(scenario())
    assert "\nevent: warning\n" in blocks[0]
    assert latency < 2  # far inside the 30 s poll interval
    assert blocks[-1].startswith("event: end")
    assert not work_runs._ASYNC_WAITERS


# --- single records by key ------------------------------------------------------------------


class _CountingJson:
    def __init__(self) -> None:
        self.loads_calls = 0

    def loads(self, *args, **kwargs):
        self.loads_calls += 1
        return json.loads(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(json, name)


def test_opening_one_conversation_decodes_only_that_conversation(cfg, monkeypatch) -> None:
    ids = [create_conversation(f"Chat {index}", cfg)["conversation_id"] for index in range(200)]
    counter = _CountingJson()
    monkeypatch.setattr(db, "json", counter)
    found = get_conversation(ids[137], cfg)
    assert found is not None and found["conversation_id"] == ids[137] and found["title"] == "Chat 137"
    assert counter.loads_calls == 1
    assert get_conversation("missing", cfg) is None


def test_run_detail_reads_one_row_and_keeps_the_not_found_answer(cfg, monkeypatch) -> None:
    for index in range(50):
        upsert_payload("runs", "run_id", {"run_id": f"run_{index:03d}", "question": f"q{index}"}, cfg.sqlite_path)
    client = TestClient(create_app(cfg))
    counter = _CountingJson()
    monkeypatch.setattr(db, "json", counter)
    assert client.get("/runs/run_031").json() == {"run_id": "run_031", "question": "q31"}
    assert counter.loads_calls == 1
    missing = client.get("/runs/nope")
    assert missing.status_code == 404


# --- the conversation list ------------------------------------------------------------------


def _old_list_conversations(cfg) -> list[dict]:
    """The implementation before Q2, kept here as the reference."""
    summaries = []
    for conversation in list_payloads("conversations", cfg.sqlite_path):
        turns = conversation.get("turns", [])
        summaries.append(
            {
                "conversation_id": conversation.get("conversation_id"),
                "title": conversation.get("title", DEFAULT_TITLE),
                "created_at": conversation.get("created_at"),
                "updated_at": conversation.get("updated_at"),
                "turn_count": len(turns),
                "model": conversation.get("model"),
                "last_status": turns[-1].get("status") if turns else "EMPTY",
            }
        )
    return sorted(summaries, key=lambda item: item.get("updated_at") or "", reverse=True)


def _varied_conversations(cfg) -> None:
    rows = [
        {"conversation_id": "a", "title": "Plain", "created_at": "t1", "updated_at": "2026-01-02", "turns": [{"status": "OK"}]},
        {"conversation_id": "b", "created_at": "t1", "updated_at": "2026-01-02", "turns": []},  # no title, tie
        {"conversation_id": "c", "title": None, "updated_at": "2026-01-03", "model": None, "turns": [{"q": 1}]},
        {"conversation_id": "d", "title": "Ünïcode ✓", "updated_at": "2026-01-01",
         "model": {"model_provider": "local", "model_name": "m"}, "turns": [{"status": "A"}, {"status": "FAILED"}]},
        {"conversation_id": "e", "title": "No turns key"},  # no updated_at, no turns
        {"conversation_id": "g", "title": "Odd status", "updated_at": "2026-01-04", "turns": [{"status": {"code": 3}}]},
        {"conversation_id": "h", "title": "", "updated_at": "2026-01-02", "turns": [{"status": None}], "model": "plain"},
    ]
    for row in rows:
        upsert_payload("conversations", "conversation_id", row, cfg.sqlite_path)


def test_the_list_is_unchanged_by_reading_summaries_in_sqlite(cfg) -> None:
    _varied_conversations(cfg)
    for index in range(30):
        create_conversation(f"Generated {index}", cfg)
    assert list_conversations(cfg) == _old_list_conversations(cfg)


def test_the_unpaged_responses_keep_their_shape(cfg) -> None:
    _varied_conversations(cfg)
    upsert_payload("runs", "run_id", {"run_id": "r1"}, cfg.sqlite_path)
    client = TestClient(create_app(cfg))
    conversations = client.get("/conversations").json()
    assert set(conversations) == {"conversations"}
    assert [row["conversation_id"] for row in conversations["conversations"]] == [
        row["conversation_id"] for row in _old_list_conversations(cfg)
    ]
    assert client.get("/runs").json() == {"runs": [{"run_id": "r1"}]}


def _walk(client: TestClient, path: str, key: str, limit: int, between=None) -> list[dict]:
    items: list[dict] = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": limit, **({"cursor": cursor} if cursor else {})}
        body = client.get(path, params=params).json()
        items.extend(body[key])
        cursor = body["next_cursor"]
        pages += 1
        if between and pages == 1:
            between()
        if not cursor:
            return items


@pytest.mark.parametrize("limit", [1, 7, 200])
def test_paging_the_conversation_list_yields_the_unpaged_list(cfg, limit) -> None:
    _varied_conversations(cfg)
    for index in range(25):
        create_conversation(f"Generated {index}", cfg)
    client = TestClient(create_app(cfg))
    expected = client.get("/conversations").json()["conversations"]
    newcomer: list[str] = []
    paged = _walk(
        client, "/conversations", "conversations", limit,
        between=lambda: newcomer.append(create_conversation("Arrived mid-walk", cfg)["conversation_id"]),
    )
    ids = [row["conversation_id"] for row in paged]
    assert len(ids) == len(set(ids))
    assert newcomer[0] not in ids  # a chat created mid-walk sorts before the cursor, so it is not repeated or mixed in
    assert [row for row in paged if row["conversation_id"] not in newcomer] == expected


@pytest.mark.parametrize("limit", [1, 7, 200])
def test_paging_the_run_history_yields_the_unpaged_list(cfg, limit) -> None:
    for index in range(23):
        upsert_payload("runs", "run_id", {"run_id": f"run_{index:03d}"}, cfg.sqlite_path)
    client = TestClient(create_app(cfg))
    expected = client.get("/runs").json()["runs"]
    paged = _walk(
        client, "/runs", "runs", limit,
        between=lambda: upsert_payload("runs", "run_id", {"run_id": "run_late"}, cfg.sqlite_path),
    )
    assert paged[: len(expected)] == expected
    assert [row["run_id"] for row in paged[len(expected):]] in ([], ["run_late"])


def test_a_bad_cursor_is_refused(cfg) -> None:
    client = TestClient(create_app(cfg))
    assert client.get("/conversations", params={"cursor": "not-a-cursor"}).status_code == 400
    assert client.get("/runs", params={"cursor": "abc"}).status_code == 400
    assert client.get("/conversations", params={"limit": 0}).json()["next_cursor"] is None
