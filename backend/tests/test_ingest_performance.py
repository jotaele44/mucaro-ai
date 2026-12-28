"""Phase 5: folder ingestion does the same work once per folder, not once per file, with identical results."""
from __future__ import annotations

import sqlite3
import json
from pathlib import Path

import pytest

from backend.app import ingestion, semantic_store
from backend.app.ingestion import get_chunks, get_sources, ingest_file, ingest_folder
from backend.app.services import answer_question
from backend.app.semantic_store import build_semantic_store, semantic_store_path
from backend.app.vector_index import fingerprint_chunks
from backend.tests.test_api import make_settings

FILES = 20


def _folder(root: Path) -> Path:
    folder = root / "library"
    folder.mkdir(parents=True)
    for index in range(FILES):
        (folder / f"note_{index:02d}.md").write_text(
            f"# Note {index}\n\nSource lineage note number {index} binds chunk {index} to its source identity. "
            + ("Additional context sentence for chunking. " * 40),
            encoding="utf-8",
        )
    return folder


def _counting(monkeypatch, module, name):
    calls = {"n": 0}
    original = getattr(module, name)

    def wrapped(*args, **kwargs):
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapped)
    return calls


def _library(cfg) -> dict:
    store = json.loads(semantic_store_path(cfg).read_text(encoding="utf-8"))
    return {
        "sources": sorted(source["source_id"] for source in get_sources(cfg)),
        "chunk_ids": sorted(chunk["chunk_id"] for chunk in get_chunks(cfg)),
        "fingerprint": fingerprint_chunks(sorted(get_chunks(cfg), key=lambda chunk: chunk["chunk_id"])),
        "embeddings": {entry["chunk"]["chunk_id"]: entry["embedding"] for entry in store["entries"]},
    }


def test_a_folder_builds_each_index_once_and_matches_file_by_file_ingest(tmp_path: Path, monkeypatch) -> None:
    folder = _folder(tmp_path / "in")
    batch_cfg = make_settings(tmp_path / "batch")
    index_builds = _counting(monkeypatch, ingestion, "build_persistent_index")
    store_builds = _counting(monkeypatch, ingestion, "build_semantic_store")
    chunk_writes = {"n": 0}
    real_write = ingestion.write_json

    def counting_write(path, payload):
        if Path(path).name == ingestion.CHUNKS_NAME:
            chunk_writes["n"] += 1
        return real_write(path, payload)

    monkeypatch.setattr(ingestion, "write_json", counting_write)

    result = ingest_folder(folder, batch_cfg)
    assert result["files_ingested"] == FILES and not result["failed"]
    assert (index_builds["n"], store_builds["n"], chunk_writes["n"]) == (1, 1, 1)
    monkeypatch.undo()

    sequential_cfg = make_settings(tmp_path / "sequential")
    for path in sorted(folder.iterdir()):
        ingest_file(path, sequential_cfg)
    assert _library(batch_cfg) == _library(sequential_cfg)


def test_reingesting_one_file_embeds_only_its_chunks(tmp_path: Path, monkeypatch) -> None:
    cfg = make_settings(tmp_path / "ws")
    folder = _folder(tmp_path / "in")
    ingest_folder(folder, cfg)
    library_chunks = len(get_chunks(cfg))

    changed = folder / "note_03.md"
    changed.write_text("A rewritten note about provenance and citation records.", encoding="utf-8")
    embeds = _counting(monkeypatch, semantic_store, "embed_text")
    result = ingest_file(changed, cfg)

    assert embeds["n"] == result["chunks_added"] < library_chunks


def test_an_incremental_semantic_store_equals_a_full_rebuild(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path / "ws")
    ingest_folder(_folder(tmp_path / "in"), cfg)
    incremental = json.loads(semantic_store_path(cfg).read_text(encoding="utf-8"))

    semantic_store_path(cfg).unlink()
    build_semantic_store(get_chunks(cfg), cfg)
    full = json.loads(semantic_store_path(cfg).read_text(encoding="utf-8"))

    for payload in (incremental, full):
        payload.pop("built_at")
    assert incremental == full


def test_a_bad_file_in_a_folder_is_counted_and_the_rest_are_stored(tmp_path: Path) -> None:
    cfg = make_settings(tmp_path / "ws")
    folder = _folder(tmp_path / "in")
    (folder / "broken.pdf").write_bytes(b"%PDF-1.7 this is not a real pdf")
    result = ingest_folder(folder, cfg)

    assert result["entries_seen"] == result["files_ingested"] + len(result["skipped"]) + len(result["failed"])
    assert [row["name"] for row in result["failed"]] == ["broken.pdf"]
    assert result["status"] == "INGEST_FOLDER_PARTIAL"
    assert len(get_sources(cfg)) == FILES
    assert {row["index_status"] for row in result["results"]} == {"INDEX_OK"}


def test_ingest_and_a_question_leave_no_database_connection_open(tmp_path: Path, monkeypatch) -> None:
    from backend.app import db

    opened: list[sqlite3.Connection] = []
    real_connect = db.sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)  # a strong reference, so garbage collection cannot close it for us
        return conn

    monkeypatch.setattr(db.sqlite3, "connect", tracking_connect)
    cfg = make_settings(tmp_path / "ws")
    note = tmp_path / "lineage.md"
    note.write_text("Source lineage binds every chunk to a SHA-256 source identity.", encoding="utf-8")
    ingest_file(note, cfg)
    answer_question("How does source lineage work?", cfg=cfg)

    still_open = []
    for conn in opened:
        try:
            conn.execute("SELECT 1")
            still_open.append(conn)
        except sqlite3.ProgrammingError:
            pass  # closed
    assert opened and not still_open


@pytest.mark.parametrize("rows", [0, 1, 25])
def test_batched_upserts_write_every_row(tmp_path: Path, rows: int) -> None:
    from backend.app.db import init_db, list_payloads, upsert_payloads

    path = tmp_path / "db.sqlite3"
    init_db(path)
    payloads = [{"chunk_id": f"c{i}", "source_id": "s", "text": str(i)} for i in range(rows)]
    assert upsert_payloads("chunks", "chunk_id", payloads, path) == rows
    assert [row["chunk_id"] for row in list_payloads("chunks", path)] == [p["chunk_id"] for p in payloads]
