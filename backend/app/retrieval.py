from __future__ import annotations

import math
import threading
from collections import Counter, OrderedDict
from typing import Any

from .config import Settings, settings
from .ingestion import get_chunks
from .semantic_store import load_semantic_store_prepared, query_semantic_store
from .utils import tokenize
from .vector_index import (
    cosine_similarity,
    fingerprint_chunks,
    load_persistent_index_prepared,
    tfidf_vector,
    tfidf_vectors,
)


class RetrievalError(RuntimeError):
    pass


MIN_TOP_K = 1
MAX_TOP_K = 20
RETRIEVAL_STRATEGIES = {"lexical", "vector", "bm25", "hybrid", "persistent", "semantic"}
BM25_K1 = 1.2
BM25_B = 0.75


def _error(status: str, query: str, *, warnings: list[str] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {"status": status, "query": query, "retrieved_chunks": []}
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def _coerce_chunk_index(value: Any, fallback: int, chunk_id: str, warnings: list[str]) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        warnings.append(f"MALFORMED_CHUNK_INDEX:chunk_id={chunk_id}")
        return fallback


def _normalize_chunk(chunk: dict[str, Any], index: int, warnings: list[str]) -> dict[str, Any] | None:
    chunk_id = chunk.get("chunk_id")
    source_id = chunk.get("source_id")
    text = chunk.get("text")
    if not isinstance(chunk_id, str) or not chunk_id.strip():
        warnings.append(f"MALFORMED_CHUNK_MISSING_CHUNK_ID:index={index}")
        return None
    if not isinstance(source_id, str) or not source_id.strip():
        warnings.append(f"MALFORMED_CHUNK_MISSING_SOURCE_ID:chunk_id={chunk_id}")
        return None
    if not isinstance(text, str) or not text.strip():
        warnings.append(f"MALFORMED_CHUNK_EMPTY_TEXT:chunk_id={chunk_id}")
        return None
    normalized = dict(chunk)
    normalized["chunk_id"] = chunk_id
    normalized["source_id"] = source_id
    normalized["text"] = text
    normalized["chunk_index"] = _coerce_chunk_index(chunk.get("chunk_index", index), index, chunk_id, warnings)
    return normalized


def _normalize_chunks(chunks: list[dict[str, Any]], warnings: list[str]) -> list[dict[str, Any]]:
    normalized_chunks: list[dict[str, Any]] = []
    seen_chunk_ids: set[str] = set()
    for index, raw_chunk in enumerate(chunks):
        chunk = _normalize_chunk(raw_chunk, index, warnings)
        if chunk is None:
            continue
        chunk_id = chunk["chunk_id"]
        if chunk_id in seen_chunk_ids:
            warnings.append(f"DUPLICATE_CHUNK_ID:chunk_id={chunk_id}")
        seen_chunk_ids.add(chunk_id)
        normalized_chunks.append(chunk)
    return normalized_chunks


_MISSING_INDEX = ("__missing_chunk_index__",)


class _Corpus:
    """Everything retrieval derives from the library alone, computed once per library version.

    Built from the same _normalize_chunk checks as before (same warnings, same order). Only the four fields that
    normalisation and fingerprinting read are kept; each result is still built from the caller's own chunk dict, so
    every other field stays current. Token lists, counters, TF-IDF vectors and BM25 statistics are computed on first
    use by the strategy that needs them.
    """

    def __init__(self, chunks: list[dict[str, Any]]) -> None:
        warnings: list[str] = []
        positions: list[int] = []
        fields: list[tuple[str, str, str, int]] = []
        seen_chunk_ids: set[str] = set()
        for index, raw_chunk in enumerate(chunks):
            chunk = _normalize_chunk(raw_chunk, index, warnings)
            if chunk is None:
                continue
            chunk_id = chunk["chunk_id"]
            if chunk_id in seen_chunk_ids:
                warnings.append(f"DUPLICATE_CHUNK_ID:chunk_id={chunk_id}")
            seen_chunk_ids.add(chunk_id)
            positions.append(index)
            fields.append((chunk_id, chunk["source_id"], chunk["text"], chunk["chunk_index"]))
        self.warnings = tuple(warnings)
        self.positions = tuple(positions)
        self.fields = tuple(fields)
        self._fingerprint_source = [
            {"chunk_id": c.get("chunk_id", ""), "source_id": c.get("source_id", ""), "chunk_index": c.get("chunk_index"), "text": c.get("text", "")}
            for c in chunks
        ]
        self._lock = threading.Lock()
        self._tokens: list[list[str]] | None = None
        self._counts: list[Counter[str]] | None = None
        self._tfidf: tuple[list[dict[str, float]], dict[str, float]] | None = None
        self._bm25: tuple[list[int], float, Counter[str]] | None = None
        self._postings: dict[str, tuple[int, ...]] | None = None
        self._fingerprint: str | None = None

    def tokens(self) -> list[list[str]]:
        if self._tokens is None:
            self._tokens = [tokenize(text) for _, _, text, _ in self.fields]
        return self._tokens

    def counts(self) -> list[Counter[str]]:
        if self._counts is None:
            self._counts = [Counter(tokens) for tokens in self.tokens()]
        return self._counts

    def tfidf(self) -> tuple[list[dict[str, float]], dict[str, float]]:
        if self._tfidf is None:
            self._tfidf = tfidf_vectors(self.tokens())
        return self._tfidf

    def bm25(self) -> tuple[list[int], float, Counter[str]]:
        if self._bm25 is None:
            tokenized = self.tokens()
            doc_lengths = [len(tokens) for tokens in tokenized]
            avg_doc_length = sum(doc_lengths) / len(doc_lengths) if doc_lengths else 0.0
            document_frequencies: Counter[str] = Counter()
            for tokens in tokenized:
                document_frequencies.update(set(tokens))
            self._bm25 = (doc_lengths, avg_doc_length, document_frequencies)
        return self._bm25

    def postings(self) -> dict[str, tuple[int, ...]]:
        """Inverted index: each term to the ascending entries whose tokens contain it."""
        if self._postings is None:
            building: dict[str, list[int]] = {}
            for entry, tokens in enumerate(self.tokens()):
                for term in set(tokens):
                    building.setdefault(term, []).append(entry)
            self._postings = {term: tuple(entries) for term, entries in building.items()}
        return self._postings

    def candidates(self, terms: Any) -> list[int]:
        """Entries sharing at least one of terms, in ascending order. Every strategy scores a chunk that shares no
        query term as zero and drops it, so scoring only these gives the same results as scanning every entry."""
        return _union_postings(self.postings(), terms)

    def fingerprint(self) -> str:
        if self._fingerprint is None:
            self._fingerprint = fingerprint_chunks(self._fingerprint_source)
        return self._fingerprint

    def item(self, chunks: list[dict[str, Any]], entry: int) -> dict[str, Any]:
        """The normalized chunk for entry, exactly as _normalize_chunk would build it from the caller's dict."""
        normalized = dict(chunks[self.positions[entry]])
        chunk_id, source_id, text, chunk_index = self.fields[entry]
        normalized["chunk_id"] = chunk_id
        normalized["source_id"] = source_id
        normalized["text"] = text
        normalized["chunk_index"] = chunk_index
        return normalized


def _union_postings(postings: dict[Any, tuple[int, ...]], terms: Any) -> list[int]:
    found: set[int] = set()
    for term in terms:
        entries = postings.get(term)
        if entries:
            found.update(entries)
    return sorted(found)


_CORPUS_CACHE: OrderedDict[tuple, _Corpus] = OrderedDict()
_CORPUS_CACHE_SIZE = 4
_CORPUS_CACHE_LOCK = threading.Lock()


def _corpus(chunks: list[dict[str, Any]]) -> _Corpus:
    """The cached corpus for this exact library content (compared by value, not only by hash)."""
    try:
        key = tuple(
            (c.get("chunk_id"), c.get("source_id"), c.get("chunk_index", _MISSING_INDEX), c.get("text"))
            if isinstance(c, dict) else (None, None, None, None)
            for c in chunks
        )
        hash(key)
    except TypeError:  # an unhashable field: compute without caching
        return _Corpus(chunks)
    with _CORPUS_CACHE_LOCK:
        corpus = _CORPUS_CACHE.get(key)
        if corpus is not None:
            _CORPUS_CACHE.move_to_end(key)
            return corpus
    corpus = _Corpus(chunks)
    with _CORPUS_CACHE_LOCK:
        _CORPUS_CACHE[key] = corpus
        while len(_CORPUS_CACHE) > _CORPUS_CACHE_SIZE:
            _CORPUS_CACHE.popitem(last=False)
    return corpus


def _validate_inputs(query: str, top_k: int) -> dict[str, Any] | None:
    if not query.strip():
        raise RetrievalError("ERROR_EMPTY_QUERY")
    if top_k < MIN_TOP_K or top_k > MAX_TOP_K:
        return _error("ERROR_INVALID_TOP_K", query, warnings=[f"TOP_K_RANGE:{MIN_TOP_K}-{MAX_TOP_K}"])
    return None


def _lexical_score(q_counts: Counter[str], c_counts: Counter[str]) -> float:
    overlap = sum(min(q_counts[t], c_counts[t]) for t in q_counts)
    if overlap == 0:
        return 0.0
    norm = math.sqrt(sum(v * v for v in q_counts.values())) * math.sqrt(sum(v * v for v in c_counts.values()))
    cosine = float(overlap / norm) if norm else 0.0
    query_coverage = len(set(q_counts).intersection(c_counts)) / max(1, len(set(q_counts)))
    return (0.8 * cosine) + (0.2 * query_coverage)


def _rank(scored: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        scored,
        key=lambda x: (
            -x["score"],
            -x.get("vector_score", 0.0),
            -x.get("lexical_score", 0.0),
            x.get("source_id", ""),
            x.get("chunk_index", 0),
            x.get("chunk_id", ""),
        ),
    )


def _prepare_chunks(
    query: str,
    chunks: list[dict[str, Any]] | None,
    top_k: int,
) -> tuple[dict[str, Any] | None, _Corpus | None, list[dict[str, Any]], list[str]]:
    validation_error = _validate_inputs(query, top_k)
    if validation_error is not None:
        return validation_error, None, [], []
    chunks = get_chunks() if chunks is None else chunks
    if not chunks:
        return _error("ERROR_NO_SOURCES", query), None, [], []
    corpus = _corpus(chunks)
    warnings = list(corpus.warnings)
    if not corpus.fields:
        return _error("ERROR_NO_VALID_CHUNKS", query, warnings=warnings), None, [], warnings
    return None, corpus, chunks, warnings


def lexical_retrieve(query: str, chunks: list[dict[str, Any]] | None = None, *, top_k: int = 5) -> dict[str, Any]:
    early_result, corpus, chunks, warnings = _prepare_chunks(query, chunks, top_k)
    if early_result is not None:
        return early_result
    q_tokens = tokenize(query)
    q_counts = Counter(q_tokens)
    scored: list[dict[str, Any]] = []
    all_tokens, all_counts = corpus.tokens(), corpus.counts()
    for entry in corpus.candidates(q_counts):
        c_tokens, c_counts = all_tokens[entry], all_counts[entry]
        if not c_tokens:
            continue
        score = _lexical_score(q_counts, c_counts)
        if score <= 0:
            continue
        item = corpus.item(chunks, entry)
        item["score"] = round(score, 6)
        item["retrieval_strategy"] = "lexical_v2"
        item["matched_terms"] = sorted(set(q_counts).intersection(c_counts))[:20]
        scored.append(item)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=warnings)
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": _rank(scored)[:top_k]}
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def vector_retrieve(query: str, chunks: list[dict[str, Any]] | None = None, *, top_k: int = 5) -> dict[str, Any]:
    early_result, corpus, chunks, warnings = _prepare_chunks(query, chunks, top_k)
    if early_result is not None:
        return early_result
    q_tokens = tokenize(query)
    chunk_vectors, idf = corpus.tfidf()
    query_vector = tfidf_vector(q_tokens, idf)
    scored: list[dict[str, Any]] = []
    all_tokens = corpus.tokens()
    for entry in corpus.candidates(q_tokens):
        c_tokens, chunk_vector = all_tokens[entry], chunk_vectors[entry]
        score = cosine_similarity(query_vector, chunk_vector)
        if score <= 0:
            continue
        item = corpus.item(chunks, entry)
        item["score"] = round(score, 6)
        item["retrieval_strategy"] = "vector_tfidf_v1"
        item["matched_terms"] = sorted(set(q_tokens).intersection(c_tokens))[:20]
        scored.append(item)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=warnings)
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": _rank(scored)[:top_k]}
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def bm25_retrieve(query: str, chunks: list[dict[str, Any]] | None = None, *, top_k: int = 5) -> dict[str, Any]:
    early_result, corpus, chunks, warnings = _prepare_chunks(query, chunks, top_k)
    if early_result is not None:
        return early_result
    q_tokens = tokenize(query)
    tokenized_chunks = corpus.tokens()
    doc_lengths, avg_doc_length, document_frequencies = corpus.bm25()
    document_count = len(tokenized_chunks)

    scored: list[dict[str, Any]] = []
    all_counts = corpus.counts()
    for entry in corpus.candidates(q_tokens):
        c_tokens, c_counts, doc_length = tokenized_chunks[entry], all_counts[entry], doc_lengths[entry]
        if not c_tokens or avg_doc_length <= 0:
            continue
        score = 0.0
        for term in sorted(set(q_tokens)):
            term_frequency = c_counts.get(term, 0)
            if term_frequency <= 0:
                continue
            doc_frequency = document_frequencies[term]
            idf = math.log(1 + ((document_count - doc_frequency + 0.5) / (doc_frequency + 0.5)))
            denominator = term_frequency + BM25_K1 * (1 - BM25_B + BM25_B * (doc_length / avg_doc_length))
            score += idf * ((term_frequency * (BM25_K1 + 1)) / denominator)
        if score <= 0:
            continue
        item = corpus.item(chunks, entry)
        item["score"] = round(score, 6)
        item["bm25_score"] = round(score, 6)
        item["retrieval_strategy"] = "bm25_v1"
        item["matched_terms"] = sorted(set(q_tokens).intersection(c_counts))[:20]
        scored.append(item)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=warnings)
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": _rank(scored)[:top_k]}
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def hybrid_retrieve(query: str, chunks: list[dict[str, Any]] | None = None, *, top_k: int = 5) -> dict[str, Any]:
    early_result, corpus, chunks, warnings = _prepare_chunks(query, chunks, top_k)
    if early_result is not None:
        return early_result
    q_tokens = tokenize(query)
    q_counts = Counter(q_tokens)
    chunk_vectors, idf = corpus.tfidf()
    query_vector = tfidf_vector(q_tokens, idf)
    scored: list[dict[str, Any]] = []
    all_tokens, all_counts = corpus.tokens(), corpus.counts()
    for entry in corpus.candidates(q_counts):
        c_tokens, c_counts, chunk_vector = all_tokens[entry], all_counts[entry], chunk_vectors[entry]
        lexical_score = _lexical_score(q_counts, c_counts)
        vector_score = cosine_similarity(query_vector, chunk_vector)
        if lexical_score <= 0 and vector_score <= 0:
            continue
        score = (0.45 * lexical_score) + (0.55 * vector_score)
        item = corpus.item(chunks, entry)
        item["score"] = round(score, 6)
        item["lexical_score"] = round(lexical_score, 6)
        item["vector_score"] = round(vector_score, 6)
        item["retrieval_strategy"] = "hybrid_tfidf_v1"
        item["matched_terms"] = sorted(set(q_tokens).intersection(c_tokens))[:20]
        scored.append(item)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=warnings)
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": _rank(scored)[:top_k]}
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def persistent_retrieve(
    query: str,
    chunks: list[dict[str, Any]] | None = None,
    *,
    top_k: int = 5,
    cfg: Settings = settings,
) -> dict[str, Any]:
    validation_error = _validate_inputs(query, top_k)
    if validation_error is not None:
        return validation_error
    chunks = get_chunks(cfg) if chunks is None else chunks
    if not chunks:
        return _error("ERROR_NO_SOURCES", query)
    loaded = load_persistent_index_prepared(cfg)
    if loaded is None:
        return _error("ERROR_PERSISTENT_INDEX_MISSING", query, warnings=["RUN_INGEST_TO_BUILD_INDEX"])
    index, prepared_entries, idf, postings = loaded
    if index.get("chunks_fingerprint") != _corpus(chunks).fingerprint():
        return _error("ERROR_PERSISTENT_INDEX_STALE", query, warnings=["RUN_INGEST_TO_REBUILD_INDEX"])

    entries = index.get("entries", [])
    if not isinstance(index.get("idf", {}), dict) or not isinstance(entries, list) or not entries:
        return _error("ERROR_PERSISTENT_INDEX_EMPTY", query)

    q_tokens = tokenize(query)
    query_vector = tfidf_vector(q_tokens, idf)
    q_token_set = set(q_tokens)
    scored: list[dict[str, Any]] = []
    for position in _union_postings(postings, [term for term, value in query_vector.items() if value]):
        chunk, vector, token_set = prepared_entries[position]
        vector_score = cosine_similarity(query_vector, vector)
        if vector_score <= 0:
            continue
        item = dict(chunk)
        item["score"] = round(vector_score, 6)
        item["vector_score"] = round(vector_score, 6)
        item["retrieval_strategy"] = "persistent_tfidf_v1"
        item["matched_terms"] = sorted(q_token_set.intersection(token_set))[:20] if token_set is not None else []
        scored.append(item)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=list(index.get("warnings", [])))
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": _rank(scored)[:top_k]}
    warnings = index.get("warnings", [])
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def semantic_retrieve(
    query: str,
    chunks: list[dict[str, Any]] | None = None,
    *,
    top_k: int = 5,
    cfg: Settings = settings,
) -> dict[str, Any]:
    validation_error = _validate_inputs(query, top_k)
    if validation_error is not None:
        return validation_error
    chunks = get_chunks(cfg) if chunks is None else chunks
    if not chunks:
        return _error("ERROR_NO_SOURCES", query)
    loaded = load_semantic_store_prepared(cfg)
    if loaded is None:
        return _error("ERROR_SEMANTIC_STORE_MISSING", query, warnings=["RUN_SOURCES_REINDEX_TO_BUILD_SEMANTIC_STORE"])
    store, prepared = loaded
    if store.get("chunks_fingerprint") != _corpus(chunks).fingerprint():
        return _error("ERROR_SEMANTIC_STORE_STALE", query, warnings=["RUN_SOURCES_REINDEX_TO_REBUILD_SEMANTIC_STORE"])
    entries = store.get("entries", [])
    if not isinstance(entries, list) or not entries:
        return _error("ERROR_SEMANTIC_STORE_EMPTY", query)

    scored = query_semantic_store(query, store, top_k=top_k, prepared=prepared)
    if not scored:
        return _error("ERROR_NO_RETRIEVAL_CONTEXT", query, warnings=list(store.get("warnings", [])))
    result: dict[str, Any] = {"status": "RETRIEVAL_OK", "query": query, "retrieved_chunks": scored}
    warnings = store.get("warnings", [])
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


def retrieve(
    query: str,
    chunks: list[dict[str, Any]] | None = None,
    *,
    top_k: int = 5,
    strategy: str = "hybrid",
    cfg: Settings = settings,
) -> dict[str, Any]:
    if strategy not in RETRIEVAL_STRATEGIES:
        return _error(
            "ERROR_INVALID_RETRIEVAL_STRATEGY",
            query,
            warnings=[f"RETRIEVAL_STRATEGY_ALLOWED:{','.join(sorted(RETRIEVAL_STRATEGIES))}"],
        )
    if strategy == "lexical":
        return lexical_retrieve(query, chunks, top_k=top_k)
    if strategy == "vector":
        return vector_retrieve(query, chunks, top_k=top_k)
    if strategy == "bm25":
        return bm25_retrieve(query, chunks, top_k=top_k)
    if strategy == "persistent":
        return persistent_retrieve(query, chunks, top_k=top_k, cfg=cfg)
    if strategy == "semantic":
        return semantic_retrieve(query, chunks, top_k=top_k, cfg=cfg)
    return hybrid_retrieve(query, chunks, top_k=top_k)
