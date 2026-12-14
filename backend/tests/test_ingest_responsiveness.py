"""Phase 5B: an upload does not stall the server, and questions stop re-reading the chunk file each time."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import httpx

from backend.app import ingestion
from backend.app.ingestion import get_chunks, get_sources, ingest_file
from backend.app.main import create_app
from backend.tests.test_api import make_settings


def test_the_server_answers_other_requests_while_an_upload_is_parsed(tmp_path: Path, monkeypatch) -> None:
    """Both requests share one event loop, as in the real server. The upload's parser is held until a timer releases
    it; /health must answer before that. If parsing ran on the event loop, the loop would be frozen until the
    release, and /health could only answer after the upload."""
    app = create_app(make_settings(tmp_path))
    entered, release = threading.Event(), threading.Event()
    real_parse = ingestion.parse_file

    def slow_parse(path):
        entered.set()
        release.wait(timeout=20)
        return real_parse(path)

    monkeypatch.setattr(ingestion, "parse_file", slow_parse)
    timer = threading.Timer(3.0, release.set)  # frees a frozen loop, so a regression fails instead of hanging
    order: list[str] = []

    async def scenario():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:

            async def upload():
                response = await client.post("/ingest", files={"upload": ("note.md", b"# Note\n\nSource lineage.", "text/markdown")})
                order.append("upload")
                return response

            task = asyncio.create_task(upload())
            while not entered.is_set():
                await asyncio.sleep(0.01)
            health = await client.get("/health")
            order.append("health")
            return health, await task

    timer.start()
    try:
        health, uploaded = asyncio.run(scenario())
    finally:
        release.set()
        timer.cancel()
    assert health.status_code == 200
    assert uploaded.status_code == 200 and uploaded.json()["status"] == "INGEST_OK"
    assert order == ["health", "upload"]


def test_chunks_are_parsed_once_per_version_of_the_file(tmp_path: Path, monkeypatch) -> None:
    cfg = make_settings(tmp_path / "ws")
    first = tmp_path / "first.md"
    first.write_text("Source lineage binds every chunk to a source identity.", encoding="utf-8")
    ingest_file(first, cfg)

    parses = {"n": 0}
    real_read = ingestion.read_json

    def counting_read(path, default):
        if Path(path).name == ingestion.CHUNKS_NAME:
            parses["n"] += 1
        return real_read(path, default)

    monkeypatch.setattr(ingestion, "read_json", counting_read)
    ingestion._RECORD_CACHE.clear()
    assert get_chunks(cfg) == get_chunks(cfg)
    assert parses["n"] == 1

    second = tmp_path / "second.md"
    second.write_text("Citations point at retrieved chunks only.", encoding="utf-8")
    ingest_file(second, cfg)
    assert {chunk["source_id"] for chunk in get_chunks(cfg)} == {source["source_id"] for source in get_sources(cfg)}
    assert len(get_sources(cfg)) == 2


def test_a_caller_changing_a_chunk_does_not_change_the_cache(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path / "ws")
    note = tmp_path / "note.md"
    note.write_text("Source lineage binds every chunk to a source identity.", encoding="utf-8")
    ingest_file(note, cfg)

    chunks = get_chunks(cfg)
    chunks[0]["injection_signals"] = ["changed by a caller"]
    chunks.append({"chunk_id": "extra"})
    again = get_chunks(cfg)
    assert "injection_signals" not in again[0]
    assert all(chunk["chunk_id"] != "extra" for chunk in again)
