"""Retrieval scores only the chunks that share a term with the question, with results identical to a full scan.

Every strategy drops a chunk that shares no term with the query (its score is zero), so an inverted index from term
to chunks can skip those chunks without changing any result. The reference below is the same code with the
candidate lists replaced by every entry: exactly the full scan retrieval did before the index existed.
"""
from __future__ import annotations

import random
from pathlib import Path

import pytest

from backend.app import retrieval, semantic_store, vector_index
from backend.app.retrieval import retrieve
from backend.app.semantic_store import PreparedSemanticStore, build_semantic_store
from backend.app.vector_index import build_persistent_index
from backend.tests.test_api import make_settings

STRATEGIES = ["lexical", "vector", "bm25", "hybrid", "persistent", "semantic"]
VOCABULARY = [f"term{n:03d}" for n in range(180)]
RARE = ["zephyrine", "quillwort", "obsidianite"]


def _clear_caches() -> None:
    retrieval._CORPUS_CACHE.clear()
    vector_index._LOADED_INDEX.clear()
    semantic_store._LOADED_STORE.clear()


def _corpus(seed: int = 7, size: int = 300) -> list[dict]:
    rng = random.Random(seed)
    chunks = []
    for n in range(size):
        words = [rng.choice(VOCABULARY) for _ in range(rng.randint(3, 40))]
        if n % 37 == 0:
            words += [RARE[n % len(RARE)]] * rng.randint(1, 3)  # repeated rare terms
        if n % 53 == 0:
            words += ["caña", "über", "naïve"]  # non-ASCII text around ASCII tokens
        chunks.append({"chunk_id": f"c{n:04d}", "source_id": f"s{n % 17:02d}", "chunk_index": n % 11, "text": " ".join(words)})
    chunks.append({"chunk_id": "c0005", "source_id": "dup", "chunk_index": 0, "text": "term001 term002 duplicate id"})
    chunks.append({"chunk_id": "punct", "source_id": "s99", "chunk_index": 0, "text": "!!! ... ?? -- a"})  # no tokens
    chunks.append({"chunk_id": "empty", "source_id": "s99", "chunk_index": 1, "text": ""})  # skipped with a warning
    return chunks


def _queries() -> list[str]:
    rng = random.Random(11)
    queries = ["term005", "zephyrine", "quillwort term010", "nothing-in-this-library unknownword", "über caña"]
    queries += [" ".join(rng.choice(VOCABULARY + RARE) for _ in range(rng.randint(2, 12))) for _ in range(25)]
    return queries


@pytest.fixture()
def library(tmp_path: Path):
    cfg = make_settings(tmp_path / "ws")
    chunks = _corpus()
    build_persistent_index(chunks, cfg)
    build_semantic_store(chunks, cfg)
    _clear_caches()
    yield cfg, chunks
    _clear_caches()


def _all(cfg, chunks) -> list:
    return [
        retrieve(query, chunks, top_k=top_k, strategy=strategy, cfg=cfg)
        for strategy in STRATEGIES
        for query in _queries()
        for top_k in (1, 5, 20)
    ]


def _full_scan(monkeypatch, cfg) -> None:
    """Make every candidate list the full list of entries: the scan retrieval did before the index."""
    persistent_count = len(vector_index.load_persistent_index_prepared(cfg)[1])
    monkeypatch.setattr(retrieval._Corpus, "candidates", lambda self, terms: list(range(len(self.fields))))
    monkeypatch.setattr(retrieval, "_union_postings", lambda postings, terms: list(range(persistent_count)))
    monkeypatch.setattr(PreparedSemanticStore, "candidates", lambda self, terms: list(range(len(self.entries))))


def test_indexed_results_equal_a_full_scan_for_every_strategy(library, monkeypatch) -> None:
    cfg, chunks = library
    indexed = _all(cfg, chunks)
    statuses = {result["status"] for result in indexed}
    assert statuses == {"RETRIEVAL_OK", "ERROR_NO_RETRIEVAL_CONTEXT"}, statuses  # both outcomes are exercised
    with monkeypatch.context() as patch:
        _full_scan(patch, cfg)
        _clear_caches()
        scanned = _all(cfg, chunks)
    assert len(indexed) == len(scanned) == len(STRATEGIES) * len(_queries()) * 3
    for got, want in zip(indexed, scanned, strict=True):
        assert got == want


def test_unknown_terms_return_no_context_without_scoring(library, monkeypatch) -> None:
    cfg, chunks = library
    calls = {"lexical": 0, "cosine": 0}
    real_lexical, real_cosine, real_semantic_cosine = retrieval._lexical_score, retrieval.cosine_similarity, semantic_store.cosine_similarity

    def lexical(*args):
        calls["lexical"] += 1
        return real_lexical(*args)

    def cosine(*args):
        calls["cosine"] += 1
        return real_cosine(*args)

    monkeypatch.setattr(retrieval, "_lexical_score", lexical)
    monkeypatch.setattr(retrieval, "cosine_similarity", cosine)
    monkeypatch.setattr(semantic_store, "cosine_similarity", lambda *a: (calls.__setitem__("cosine", calls["cosine"] + 1), real_semantic_cosine(*a))[1])
    for strategy in STRATEGIES:
        result = retrieve("nothing-in-this-library unknownword", chunks, top_k=5, strategy=strategy, cfg=cfg)
        assert result["status"] == "ERROR_NO_RETRIEVAL_CONTEXT", strategy
    assert calls == {"lexical": 0, "cosine": 0}


def test_scoring_work_is_bounded_by_the_chunks_that_share_a_term(tmp_path, monkeypatch) -> None:
    cfg = make_settings(tmp_path / "ws")
    chunks = [{"chunk_id": f"b{n:04d}", "source_id": "big", "chunk_index": n, "text": f"common filler words number{n % 50}"} for n in range(1000)]
    for n in (17, 412, 903):
        chunks[n]["text"] += " zephyrine"
    build_persistent_index(chunks, cfg)
    build_semantic_store(chunks, cfg)
    _clear_caches()
    calls = {"lexical": 0, "cosine": 0, "semantic": 0}
    real_lexical, real_cosine, real_semantic_cosine = retrieval._lexical_score, retrieval.cosine_similarity, semantic_store.cosine_similarity

    def counted(name, real):
        def wrapper(*args):
            calls[name] += 1
            return real(*args)
        return wrapper

    monkeypatch.setattr(retrieval, "_lexical_score", counted("lexical", real_lexical))
    monkeypatch.setattr(retrieval, "cosine_similarity", counted("cosine", real_cosine))
    monkeypatch.setattr(semantic_store, "cosine_similarity", counted("semantic", real_semantic_cosine))
    expected = {"b0017", "b0412", "b0903"}
    for strategy, counter in (("lexical", "lexical"), ("vector", "cosine"), ("persistent", "cosine"), ("semantic", "semantic")):
        calls.update(lexical=0, cosine=0, semantic=0)
        result = retrieve("zephyrine", chunks, top_k=20, strategy=strategy, cfg=cfg)
        assert {item["chunk_id"] for item in result["retrieved_chunks"]} == expected, strategy
        assert calls[counter] == 3, (strategy, calls)
    calls.update(lexical=0, cosine=0, semantic=0)
    result = retrieve("zephyrine", chunks, top_k=20, strategy="hybrid", cfg=cfg)
    assert {item["chunk_id"] for item in result["retrieved_chunks"]} == expected
    assert calls["lexical"] == 3 and calls["cosine"] == 3
    result = retrieve("zephyrine", chunks, top_k=20, strategy="bm25", cfg=cfg)
    assert {item["chunk_id"] for item in result["retrieved_chunks"]} == expected


def test_postings_follow_the_library_and_rebuilt_stores(tmp_path) -> None:
    cfg = make_settings(tmp_path / "ws")
    chunks = [{"chunk_id": "a", "source_id": "s", "chunk_index": 0, "text": "alpha beta"}]
    build_persistent_index(chunks, cfg)
    build_semantic_store(chunks, cfg)
    _clear_caches()
    for strategy in STRATEGIES:
        assert retrieve("gamma", chunks, top_k=5, strategy=strategy, cfg=cfg)["status"] == "ERROR_NO_RETRIEVAL_CONTEXT", strategy
    changed = chunks + [{"chunk_id": "b", "source_id": "s", "chunk_index": 1, "text": "gamma delta"}]
    build_persistent_index(changed, cfg)
    build_semantic_store(changed, cfg)
    for strategy in STRATEGIES:  # no cache clearing: a new library and rebuilt files must be picked up on their own
        result = retrieve("gamma", changed, top_k=5, strategy=strategy, cfg=cfg)
        assert [item["chunk_id"] for item in result["retrieved_chunks"]] == ["b"], strategy
