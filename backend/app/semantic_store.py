from __future__ import annotations

import hashlib
import math
import threading
from typing import Any

from .config import Settings, settings
from .utils import tokenize, utc_now, write_json, read_json
from .vector_index import cosine_similarity, fingerprint_chunks

STORE_NAME = "semantic_store.json"
STORE_VERSION = "local_semantic_hash_store_v2"
EMBEDDING_MODEL = "local_hash_embedding_v2"
EMBEDDING_DIMENSIONS = 384
MIN_SEMANTIC_SCORE = 0.1
SEMANTIC_VECTOR_WEIGHT = 0.70
SEMANTIC_MATCHED_TERM_WEIGHT = 0.30
SEMANTIC_TOKEN_ALIASES = {
    "bound": ("bind", "binding", "tie", "tied"),
    "chunk": ("chunks",),
    "chunks": ("chunk",),
    "citation": ("cite", "cited", "citations"),
    "citations": ("citation", "cite", "cited"),
    "cite": ("citation", "citations", "cited"),
    "cited": ("citation", "citations", "cite"),
    "cites": ("citation", "citations", "cite"),
    "citing": ("citation", "citations", "cite"),
    "file": ("files", "path", "paths"),
    "files": ("file", "path", "paths"),
    "hash": ("hashes",),
    "hashes": ("hash",),
    "id": ("ids",),
    "ids": ("id",),
    "path": ("file", "files", "paths"),
    "paths": ("file", "files", "path"),
    "tie": ("bind", "binding", "bound", "tied"),
    "tied": ("bind", "binding", "bound", "tie"),
    "trace": ("traces",),
    "traces": ("trace",),
}


def semantic_store_path(cfg: Settings = settings):
    return cfg.index_dir / STORE_NAME


def _feature_sign_and_index(feature: str, dimensions: int) -> tuple[int, float]:
    digest = hashlib.sha256(feature.encode("utf-8", errors="replace")).digest()
    index = int.from_bytes(digest[:4], "big") % dimensions
    sign = 1.0 if digest[4] % 2 == 0 else -1.0
    return index, sign


def semantic_search_tokens(text: str) -> list[str]:
    search_tokens: set[str] = set()
    for token in tokenize(text):
        search_tokens.add(token)
        search_tokens.update(SEMANTIC_TOKEN_ALIASES.get(token, ()))
        if token.endswith("ies") and len(token) > 4:
            search_tokens.add(f"{token[:-3]}y")
        if token.endswith("ed") and len(token) > 4:
            search_tokens.add(token[:-1])
        if token.endswith("s") and len(token) > 3:
            search_tokens.add(token[:-1])
    return sorted(search_tokens)


def _token_features(text: str) -> list[str]:
    tokens = semantic_search_tokens(text)
    features: list[str] = []
    for token in tokens:
        features.append(f"tok:{token}")
        if len(token) >= 4:
            features.append(f"pre:{token[:4]}")
            features.append(f"suf:{token[-4:]}")
        padded = f"^{token}$"
        for size in (3, 4, 5):
            if len(padded) >= size:
                features.extend(f"ng{size}:{padded[index:index + size]}" for index in range(len(padded) - size + 1))
    return features


def embed_text(text: str, *, dimensions: int = EMBEDDING_DIMENSIONS) -> list[float]:
    vector = [0.0] * dimensions
    for feature in _token_features(text):
        index, sign = _feature_sign_and_index(feature, dimensions)
        vector[index] += sign
    norm = math.sqrt(sum(value * value for value in vector))
    if not norm:
        return vector
    return [round(value / norm, 8) for value in vector]


def _normalize_chunk(raw_chunk: dict[str, Any], fallback_index: int, warnings: list[str]) -> dict[str, Any] | None:
    chunk_id = raw_chunk.get("chunk_id")
    source_id = raw_chunk.get("source_id")
    text = raw_chunk.get("text")
    if not isinstance(chunk_id, str) or not chunk_id.strip():
        warnings.append(f"SEMANTIC_STORE_SKIP_MISSING_CHUNK_ID:index={fallback_index}")
        return None
    if not isinstance(source_id, str) or not source_id.strip():
        warnings.append(f"SEMANTIC_STORE_SKIP_MISSING_SOURCE_ID:chunk_id={chunk_id}")
        return None
    if not isinstance(text, str) or not text.strip():
        warnings.append(f"SEMANTIC_STORE_SKIP_EMPTY_TEXT:chunk_id={chunk_id}")
        return None
    chunk = dict(raw_chunk)
    chunk["chunk_id"] = chunk_id
    chunk["source_id"] = source_id
    chunk["text"] = text
    try:
        chunk["chunk_index"] = int(raw_chunk.get("chunk_index", fallback_index))
    except (TypeError, ValueError):
        warnings.append(f"SEMANTIC_STORE_COERCED_CHUNK_INDEX:chunk_id={chunk_id}")
        chunk["chunk_index"] = fallback_index
    return chunk


def _reusable_embeddings(cfg: Settings) -> dict[tuple[str, str], list[float]]:
    """Embeddings already stored, keyed by (chunk_id, text). The embedding is a pure function of the text and the
    model, so an unchanged chunk keeps its stored vector and a rebuild only embeds new or changed chunks."""
    store = load_semantic_store(cfg)
    if not store or store.get("embedding_model") != EMBEDDING_MODEL or store.get("embedding_dimensions") != EMBEDDING_DIMENSIONS:
        return {}
    reusable: dict[tuple[str, str], list[float]] = {}
    for entry in store.get("entries") or []:
        chunk = entry.get("chunk") if isinstance(entry, dict) else None
        embedding = entry.get("embedding") if isinstance(entry, dict) else None
        if isinstance(chunk, dict) and isinstance(embedding, list):
            reusable[(str(chunk.get("chunk_id")), str(chunk.get("text", "")))] = embedding
    return reusable


def build_semantic_store(chunks: list[dict[str, Any]], cfg: Settings = settings) -> dict[str, Any]:
    cfg.ensure_dirs()
    warnings: list[str] = []
    entries: list[dict[str, Any]] = []
    reusable = _reusable_embeddings(cfg)
    for fallback_index, raw_chunk in enumerate(chunks):
        chunk = _normalize_chunk(raw_chunk, fallback_index, warnings)
        if chunk is None:
            continue
        text = str(chunk.get("text", ""))
        embedding = reusable.get((chunk["chunk_id"], text))
        if embedding is None:
            embedding = embed_text(text)
        if not any(embedding):
            warnings.append(f"SEMANTIC_STORE_SKIP_EMPTY_EMBEDDING:chunk_id={chunk['chunk_id']}")
            continue
        entries.append(
            {
                "chunk": chunk,
                "embedding": embedding,
                "tokens": tokenize(str(chunk.get("text", ""))),
                "search_tokens": semantic_search_tokens(str(chunk.get("text", ""))),
            }
        )
    payload = {
        "version": STORE_VERSION,
        "status": "SEMANTIC_STORE_OK",
        "built_at": utc_now(),
        "chunk_count": len(chunks),
        "indexed_chunk_count": len(entries),
        "chunks_fingerprint": fingerprint_chunks(chunks),
        "embedding_model": EMBEDDING_MODEL,
        "embedding_dimensions": EMBEDDING_DIMENSIONS,
        "min_semantic_score": MIN_SEMANTIC_SCORE,
        "entries": entries,
        "warnings": sorted(set(warnings)),
    }
    write_json(semantic_store_path(cfg), payload)
    return payload


def load_semantic_store(cfg: Settings = settings) -> dict[str, Any] | None:
    payload = read_json(semantic_store_path(cfg), None)
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != STORE_VERSION:
        return None
    return payload


def get_semantic_store_status(chunks: list[dict[str, Any]], cfg: Settings = settings) -> dict[str, Any]:
    store = load_semantic_store(cfg)
    if store is None:
        return {
            "status": "SEMANTIC_STORE_MISSING",
            "chunk_count": len(chunks),
            "indexed_chunk_count": 0,
            "stale": bool(chunks),
        }
    stale = store.get("chunks_fingerprint") != fingerprint_chunks(chunks)
    return {
        "status": "SEMANTIC_STORE_STALE" if stale else "SEMANTIC_STORE_OK",
        "version": store.get("version"),
        "embedding_model": store.get("embedding_model"),
        "embedding_dimensions": store.get("embedding_dimensions"),
        "min_semantic_score": store.get("min_semantic_score", MIN_SEMANTIC_SCORE),
        "built_at": store.get("built_at"),
        "chunk_count": len(chunks),
        "indexed_chunk_count": store.get("indexed_chunk_count", 0),
        "stale": stale,
        "warnings": store.get("warnings", []),
    }


class PreparedSemanticStore:
    """The parts of a semantic store every query needs, computed once per store instead of once per question:
    each usable entry's chunk, embedding as a sparse dict, and token sets, plus search-token document frequencies and
    an inverted index from each search token to the ascending positions of the usable entries that have it.
    The values and their order are exactly what the per-query loop used to build."""

    def __init__(self, store: dict[str, Any]) -> None:
        entries = [entry for entry in store.get("entries", []) if isinstance(entry, dict)]
        self.entry_count = len(entries)
        frequency: dict[str, int] = {}
        for entry in entries:
            search_tokens = entry.get("search_tokens", entry.get("tokens", []))
            if not isinstance(search_tokens, list):
                continue
            for token in set(search_tokens):
                frequency[str(token)] = frequency.get(str(token), 0) + 1
        self.search_document_frequency = frequency
        usable: list[tuple[dict[str, Any], dict[str, float], set[Any], set[Any]]] = []
        for entry in entries:
            chunk = entry.get("chunk")
            embedding = entry.get("embedding")
            tokens = entry.get("tokens", [])
            search_tokens = entry.get("search_tokens", tokens)
            if not isinstance(chunk, dict) or not isinstance(embedding, list):
                continue
            if not isinstance(tokens, list) or not isinstance(search_tokens, list):
                continue
            usable.append(
                (chunk, {str(index): float(value) for index, value in enumerate(embedding) if value}, set(search_tokens), set(tokens))
            )
        self.entries = usable
        building: dict[Any, list[int]] = {}
        for position, (_, _, search_tokens, _) in enumerate(usable):
            for token in search_tokens:
                building.setdefault(token, []).append(position)
        self.postings = {token: tuple(positions) for token, positions in building.items()}

    def candidates(self, search_tokens: set[str]) -> list[int]:
        """Positions of the entries sharing a search token with the query, ascending. An entry with none has no
        matched terms and is skipped by the query loop, so scoring only these gives the same results."""
        found: set[int] = set()
        for token in search_tokens:
            positions = self.postings.get(token)
            if positions:
                found.update(positions)
        return sorted(found)


_LOADED_STORE: dict[str, tuple[tuple[int, int, int], dict[str, Any], PreparedSemanticStore]] = {}
_LOADED_STORE_LOCK = threading.Lock()


def load_semantic_store_prepared(cfg: Settings = settings) -> tuple[dict[str, Any], PreparedSemanticStore] | None:
    """load_semantic_store plus its prepared form, parsed once per version of the file (keyed on inode, mtime and
    size; build_semantic_store replaces the file atomically, so a rebuild is loaded again)."""
    path = semantic_store_path(cfg)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    with _LOADED_STORE_LOCK:
        cached = _LOADED_STORE.get(str(path))
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]
    store = load_semantic_store(cfg)
    if store is None:
        return None
    prepared = PreparedSemanticStore(store)
    with _LOADED_STORE_LOCK:
        _LOADED_STORE[str(path)] = (key, store, prepared)
    return store, prepared


def query_semantic_store(
    query: str, store: dict[str, Any], *, top_k: int, prepared: PreparedSemanticStore | None = None
) -> list[dict[str, Any]]:
    prepared = prepared or PreparedSemanticStore(store)
    query_embedding = embed_text(query)
    query_vector = {str(index): value for index, value in enumerate(query_embedding) if value}
    q_tokens = set(tokenize(query))
    q_search_tokens = set(semantic_search_tokens(query))
    search_document_frequency = prepared.search_document_frequency
    absent = prepared.entry_count + 1
    query_weight_total = sum(1 / max(1, search_document_frequency.get(token, absent)) for token in q_search_tokens)
    scored: list[dict[str, Any]] = []
    for position in prepared.candidates(q_search_tokens):
        chunk, embedding, search_tokens, tokens = prepared.entries[position]
        matched_terms = sorted(q_search_tokens.intersection(search_tokens))
        if not matched_terms:
            continue
        semantic_score = cosine_similarity(query_vector, embedding)
        matched_term_weight = sum(1 / max(1, search_document_frequency.get(term, absent)) for term in matched_terms)
        matched_term_score = matched_term_weight / max(query_weight_total, 1)
        score = (SEMANTIC_VECTOR_WEIGHT * semantic_score) + (SEMANTIC_MATCHED_TERM_WEIGHT * matched_term_score)
        if score < MIN_SEMANTIC_SCORE:
            continue
        item = dict(chunk)
        item["score"] = round(score, 6)
        item["semantic_score"] = round(semantic_score, 6)
        item["matched_term_score"] = round(matched_term_score, 6)
        item["retrieval_strategy"] = STORE_VERSION
        item["matched_terms"] = matched_terms[:20]
        item["exact_matched_terms"] = sorted(q_tokens.intersection(tokens))[:20]
        scored.append(item)
    return sorted(
        scored,
        key=lambda item: (
            -item["score"],
            item.get("source_id", ""),
            item.get("chunk_index", 0),
            item.get("chunk_id", ""),
        ),
    )[:top_k]
