"""Retrieval computes library-dependent work once per library version, with results identical to a cold run."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from backend.app import retrieval, semantic_store, vector_index
from backend.app.ingestion import get_chunks, ingest_file
from backend.app.retrieval import retrieve
from backend.tests.test_api import make_settings

STRATEGIES = ["hybrid", "lexical", "vector", "bm25", "persistent", "semantic"]
NOTES = {
    "lineage.md": "Source lineage binds every chunk to a SHA-256 source identity and a stable chunk id.",
    "citations.md": "Citations point at retrieved chunks only; an uncited answer is refused, and citation records are kept.",
    "offline.md": "Offline mode keeps local models and local sources; remote providers need explicit permission.",
    "ledger.md": "The release ledger records each requirement with positive and negative gates and evidence files.",
}
QUESTIONS = ["How does source lineage work?", "what do citations point at", "offline local models", "ledger evidence gates", "unrelated banana"]


def _clear_caches() -> None:
    retrieval._CORPUS_CACHE.clear()
    vector_index._LOADED_INDEX.clear()
    semantic_store._LOADED_STORE.clear()


@pytest.fixture()
def library(tmp_path: Path):
    cfg = make_settings(tmp_path / "ws")
    for name, text in NOTES.items():
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        ingest_file(path, cfg)
    _clear_caches()
    yield cfg
    _clear_caches()


def _results(cfg) -> list:
    return [
        retrieve(question, get_chunks(cfg), top_k=top_k, strategy=strategy, cfg=cfg)
        for strategy in STRATEGIES
        for question in QUESTIONS
        for top_k in (1, 3, 20)
    ]


def test_warm_cache_results_equal_cold_results_for_every_strategy(library) -> None:
    cold = []
    for strategy in STRATEGIES:
        for question in QUESTIONS:
            for top_k in (1, 3, 20):
                _clear_caches()
                cold.append(retrieve(question, get_chunks(library), top_k=top_k, strategy=strategy, cfg=library))
    _clear_caches()
    warm_first = _results(library)
    warm_second = _results(library)
    assert json.dumps(cold, sort_keys=True) == json.dumps(warm_first, sort_keys=True) == json.dumps(warm_second, sort_keys=True)
    assert any(result["status"] == "RETRIEVAL_OK" for result in cold)


def test_library_tokenisation_runs_once_across_questions_and_again_after_a_change(library, tmp_path: Path, monkeypatch) -> None:
    calls = {"n": 0}
    real_tokenize = retrieval.tokenize

    def counting(text):
        calls["n"] += 1
        return real_tokenize(text)

    monkeypatch.setattr(retrieval, "tokenize", counting)
    chunk_count = len(get_chunks(library))
    for question in QUESTIONS * 4:
        retrieve(question, get_chunks(library), top_k=3, strategy="hybrid", cfg=library)
    assert calls["n"] == chunk_count + len(QUESTIONS) * 4  # the library once, then one per question

    extra = tmp_path / "extra.md"
    extra.write_text("A new note about provenance and audit chains.", encoding="utf-8")
    ingest_file(extra, library)
    calls["n"] = 0
    result = retrieve("provenance audit chains", get_chunks(library), top_k=3, strategy="hybrid", cfg=library)
    assert calls["n"] == len(get_chunks(library)) + 1
    assert any("audit chains" in chunk["text"] for chunk in result["retrieved_chunks"])


def test_changing_a_returned_chunk_does_not_change_later_results(library) -> None:
    for strategy in STRATEGIES:
        first = retrieve("source lineage", get_chunks(library), top_k=3, strategy=strategy, cfg=library)
        snapshot = copy.deepcopy(first)
        for chunk in first["retrieved_chunks"]:
            chunk["text"] = "tampered"
            chunk["score"] = -1
        assert retrieve("source lineage", get_chunks(library), top_k=3, strategy=strategy, cfg=library) == snapshot


def test_stale_indexes_are_still_refused_when_the_library_changes_without_a_rebuild(library) -> None:
    chunks = get_chunks(library)
    for strategy in ("persistent", "semantic"):
        assert retrieve("source lineage", chunks, top_k=3, strategy=strategy, cfg=library)["status"] == "RETRIEVAL_OK"
    changed = chunks + [{"chunk_id": "chunk_new", "source_id": "src_new", "chunk_index": 0, "text": "new text not indexed"}]
    assert retrieve("source lineage", changed, strategy="persistent", cfg=library)["status"] == "ERROR_PERSISTENT_INDEX_STALE"
    assert retrieve("source lineage", changed, strategy="semantic", cfg=library)["status"] == "ERROR_SEMANTIC_STORE_STALE"


def test_a_rebuilt_index_file_is_loaded_again(library, tmp_path: Path) -> None:
    before = retrieve("quarantine procedure", get_chunks(library), top_k=3, strategy="persistent", cfg=library)
    assert before["status"] == "ERROR_NO_RETRIEVAL_CONTEXT"
    note = tmp_path / "quarantine.md"
    note.write_text("The quarantine procedure isolates a suspicious source before it is indexed.", encoding="utf-8")
    ingest_file(note, library)
    for strategy in ("persistent", "semantic"):
        after = retrieve("quarantine procedure", get_chunks(library), top_k=3, strategy=strategy, cfg=library)
        assert after["status"] == "RETRIEVAL_OK"
        assert "quarantine" in after["retrieved_chunks"][0]["text"]


def test_malformed_and_duplicate_chunks_give_the_same_warnings_and_unhashable_fields_still_work() -> None:
    chunks = [
        {"chunk_id": "a", "source_id": "s", "text": "source lineage binds chunks"},
        {"chunk_id": "", "source_id": "s", "text": "missing id"},
        {"chunk_id": "a", "source_id": "s", "text": "source lineage again", "chunk_index": "bad"},
        {"chunk_id": "b", "source_id": "s", "text": "   "},
    ]
    result = retrieve("source lineage", chunks, top_k=5, strategy="hybrid")
    assert result["warnings"] == sorted(
        {"MALFORMED_CHUNK_MISSING_CHUNK_ID:index=1", "MALFORMED_CHUNK_INDEX:chunk_id=a", "DUPLICATE_CHUNK_ID:chunk_id=a", "MALFORMED_CHUNK_EMPTY_TEXT:chunk_id=b"}
    )
    again = retrieve("source lineage", chunks, top_k=5, strategy="hybrid")
    assert again == result

    unhashable = [{"chunk_id": "c", "source_id": "s", "text": "source lineage", "chunk_index": [0]}]
    assert retrieve("source lineage", unhashable, top_k=1, strategy="lexical")["status"] == "RETRIEVAL_OK"
