from __future__ import annotations

import hashlib
import json
import math
import threading
from collections import Counter
from typing import Any

from .config import Settings, settings
from .utils import read_json, tokenize, utc_now, write_json

INDEX_NAME = "tfidf_index.json"
INDEX_VERSION = "local_tfidf_index_v1"


def _chunk_fingerprint_payload(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "chunk_id": str(chunk.get("chunk_id", "")),
            "source_id": str(chunk.get("source_id", "")),
            "chunk_index": chunk.get("chunk_index"),
            "text": str(chunk.get("text", "")),
        }
        for chunk in chunks
    ]


def fingerprint_chunks(chunks: list[dict[str, Any]]) -> str:
    payload = json.dumps(_chunk_fingerprint_payload(chunks), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


def tfidf_vector(tokens: list[str], idf: dict[str, float]) -> dict[str, float]:
    counts = Counter(tokens)
    weighted = {term: (1 + math.log(count)) * idf.get(term, 0.0) for term, count in counts.items()}
    norm = math.sqrt(sum(value * value for value in weighted.values()))
    if not norm:
        return {}
    return {term: value / norm for term, value in weighted.items()}


def tfidf_vectors(tokenized_chunks: list[list[str]]) -> tuple[list[dict[str, float]], dict[str, float]]:
    document_count = len(tokenized_chunks)
    document_frequencies: Counter[str] = Counter()
    for tokens in tokenized_chunks:
        document_frequencies.update(set(tokens))
    idf = {
        term: math.log((1 + document_count) / (1 + document_frequency)) + 1
        for term, document_frequency in document_frequencies.items()
    }
    return [tfidf_vector(tokens, idf) for tokens in tokenized_chunks], idf


def cosine_similarity(left: dict[str, float], right: dict[str, float]) -> float:
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    return sum(value * right.get(term, 0.0) for term, value in left.items())


def index_path(cfg: Settings = settings):
    return cfg.index_dir / INDEX_NAME


def build_persistent_index(chunks: list[dict[str, Any]], cfg: Settings = settings) -> dict[str, Any]:
    cfg.ensure_dirs()
    warnings: list[str] = []
    indexed: list[dict[str, Any]] = []
    for fallback_index, raw_chunk in enumerate(chunks):
        chunk_id = raw_chunk.get("chunk_id")
        source_id = raw_chunk.get("source_id")
        text = raw_chunk.get("text")
        if not isinstance(chunk_id, str) or not chunk_id.strip():
            warnings.append(f"INDEX_SKIP_MISSING_CHUNK_ID:index={fallback_index}")
            continue
        if not isinstance(source_id, str) or not source_id.strip():
            warnings.append(f"INDEX_SKIP_MISSING_SOURCE_ID:chunk_id={chunk_id}")
            continue
        if not isinstance(text, str) or not text.strip():
            warnings.append(f"INDEX_SKIP_EMPTY_TEXT:chunk_id={chunk_id}")
            continue
        tokens = tokenize(text)
        if not tokens:
            warnings.append(f"INDEX_SKIP_NO_TOKENS:chunk_id={chunk_id}")
            continue
        chunk = dict(raw_chunk)
        chunk["chunk_id"] = chunk_id
        chunk["source_id"] = source_id
        chunk["text"] = text
        try:
            chunk["chunk_index"] = int(raw_chunk.get("chunk_index", fallback_index))
        except (TypeError, ValueError):
            warnings.append(f"INDEX_COERCED_CHUNK_INDEX:chunk_id={chunk_id}")
            chunk["chunk_index"] = fallback_index
        indexed.append({"chunk": chunk, "tokens": tokens})

    vectors, idf = tfidf_vectors([entry["tokens"] for entry in indexed]) if indexed else ([], {})
    entries = [
        {
            "chunk": entry["chunk"],
            "tokens": entry["tokens"],
            "vector": vector,
        }
        for entry, vector in zip(indexed, vectors, strict=True)
    ]
    payload = {
        "version": INDEX_VERSION,
        "status": "INDEX_OK",
        "built_at": utc_now(),
        "chunk_count": len(chunks),
        "indexed_chunk_count": len(entries),
        "chunks_fingerprint": fingerprint_chunks(chunks),
        "idf": idf,
        "entries": entries,
        "warnings": sorted(set(warnings)),
    }
    write_json(index_path(cfg), payload)
    return payload


def load_persistent_index(cfg: Settings = settings) -> dict[str, Any] | None:
    payload = read_json(index_path(cfg), None)
    if not isinstance(payload, dict):
        return None
    if payload.get("version") != INDEX_VERSION:
        return None
    return payload


PreparedEntry = tuple[dict[str, Any], dict[str, float], set[str] | None]
Postings = dict[str, tuple[int, ...]]
_LOADED_INDEX: dict[str, tuple[tuple[int, int, int], dict[str, Any], list[PreparedEntry], dict[str, float], Postings]] = {}
_LOADED_INDEX_LOCK = threading.Lock()


def load_persistent_index_prepared(
    cfg: Settings = settings,
) -> tuple[dict[str, Any], list[PreparedEntry], dict[str, float], Postings] | None:
    """The persistent index with its per-entry vectors already converted, loaded once per version of the file.

    Returns (index, entries, idf, postings): each entry is (chunk, vector, token set or None when the stored tokens
    are not a list), skipping malformed entries exactly as persistent retrieval does. postings maps each term to the
    ascending positions of the entries whose vector has a non-zero weight for it: the only entries a query with that
    term can score above zero. build_persistent_index replaces the file atomically, so a rebuild changes its inode,
    mtime or size and is loaded again.
    """
    path = index_path(cfg)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    with _LOADED_INDEX_LOCK:
        cached = _LOADED_INDEX.get(str(path))
    if cached is not None and cached[0] == key:
        return cached[1], cached[2], cached[3], cached[4]
    payload = load_persistent_index(cfg)
    if payload is None:
        return None
    idf_raw = payload.get("idf", {})
    idf = {str(term): float(value) for term, value in idf_raw.items()} if isinstance(idf_raw, dict) else {}
    prepared: list[tuple[dict[str, Any], dict[str, float], set[str] | None]] = []
    entries = payload.get("entries", [])
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        chunk = entry.get("chunk")
        vector = entry.get("vector")
        tokens = entry.get("tokens", [])
        if not isinstance(chunk, dict) or not isinstance(vector, dict):
            continue
        prepared.append((chunk, {str(term): float(value) for term, value in vector.items()}, set(tokens) if isinstance(tokens, list) else None))
    building: dict[str, list[int]] = {}
    for position, (_, vector, _) in enumerate(prepared):
        for term, value in vector.items():
            if value:
                building.setdefault(term, []).append(position)
    postings = {term: tuple(positions) for term, positions in building.items()}
    with _LOADED_INDEX_LOCK:
        _LOADED_INDEX[str(path)] = (key, payload, prepared, idf, postings)
    return payload, prepared, idf, postings
