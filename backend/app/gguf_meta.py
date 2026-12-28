"""Bounded reader for the header of a GGUF model file (SD-015).

A GGUF file is untrusted input: it may be truncated, hostile or simply not a GGUF file. This module reads only the
fixed header and the metadata key-value section, never the tensor data, and every length it reads from the file is
checked against a cap before it is used. Large values (the tokenizer vocabulary is an array of well over a hundred
thousand strings) are skipped, not loaded: for an array only its element type and count are kept.

Layout read here, little-endian: magic ``GGUF``, ``uint32`` version, ``uint64`` tensor count, ``uint64`` metadata
count, then for each entry a string key, a ``uint32`` value type and the value. A string is a ``uint64`` length
followed by that many bytes.
"""
from __future__ import annotations

import hashlib
import struct
from pathlib import Path
from typing import Any, BinaryIO

GGUF_MAGIC = b"GGUF"
SUPPORTED_VERSIONS = frozenset({2, 3})

MAX_METADATA_ENTRIES = 8192
MAX_KEY_BYTES = 1024
MAX_STRING_BYTES = 16 * 1024 * 1024
MAX_KEPT_STRING_BYTES = 256
MAX_ARRAY_ELEMENTS = 50_000_000
MAX_ARRAY_DEPTH = 2
MAX_METADATA_BYTES = 512 * 1024 * 1024

_TYPE_UINT8, _TYPE_INT8, _TYPE_UINT16, _TYPE_INT16, _TYPE_UINT32, _TYPE_INT32 = range(6)
_TYPE_FLOAT32, _TYPE_BOOL, _TYPE_STRING, _TYPE_ARRAY, _TYPE_UINT64, _TYPE_INT64, _TYPE_FLOAT64 = range(6, 13)

_SCALAR_FORMATS: dict[int, str] = {
    _TYPE_UINT8: "<B",
    _TYPE_INT8: "<b",
    _TYPE_UINT16: "<H",
    _TYPE_INT16: "<h",
    _TYPE_UINT32: "<I",
    _TYPE_INT32: "<i",
    _TYPE_FLOAT32: "<f",
    _TYPE_BOOL: "<B",
    _TYPE_UINT64: "<Q",
    _TYPE_INT64: "<q",
    _TYPE_FLOAT64: "<d",
}
_TYPE_NAMES: dict[int, str] = {
    _TYPE_UINT8: "uint8",
    _TYPE_INT8: "int8",
    _TYPE_UINT16: "uint16",
    _TYPE_INT16: "int16",
    _TYPE_UINT32: "uint32",
    _TYPE_INT32: "int32",
    _TYPE_FLOAT32: "float32",
    _TYPE_BOOL: "bool",
    _TYPE_STRING: "string",
    _TYPE_ARRAY: "array",
    _TYPE_UINT64: "uint64",
    _TYPE_INT64: "int64",
    _TYPE_FLOAT64: "float64",
}

CHAT_TEMPLATE_KEY = "tokenizer.chat_template"


class GGUFError(ValueError):
    def __init__(self, status: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class _Reader:
    """Reads from the file and counts the bytes consumed, so the metadata section has a total budget."""

    def __init__(self, handle: BinaryIO):
        self.handle = handle
        self.consumed = 0

    def _charge(self, count: int) -> None:
        self.consumed += count
        if self.consumed > MAX_METADATA_BYTES:
            raise GGUFError("ERROR_GGUF_METADATA_TOO_LARGE", f"metadata exceeds {MAX_METADATA_BYTES} bytes")

    def read(self, count: int) -> bytes:
        self._charge(count)
        data = self.handle.read(count)
        if len(data) != count:
            raise GGUFError("ERROR_GGUF_TRUNCATED", "file ended inside the header")
        return data

    def skip(self, count: int) -> None:
        self._charge(count)
        start = self.handle.tell()
        self.handle.seek(count, 1)
        # Seeking past the end succeeds silently, so prove the last skipped byte exists.
        if count:
            self.handle.seek(start + count - 1)
            if len(self.handle.read(1)) != 1:
                raise GGUFError("ERROR_GGUF_TRUNCATED", "file ended inside the header")

    def unpack(self, fmt: str) -> Any:
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))[0]

    def length(self, cap: int, what: str) -> int:
        value = int(self.unpack("<Q"))
        if value > cap:
            raise GGUFError("ERROR_GGUF_FIELD_TOO_LARGE", f"{what} length {value} exceeds {cap}")
        return value


def _read_value(reader: _Reader, value_type: int, depth: int = 0) -> dict[str, Any]:
    """Return a small description of one value. Only short strings and scalars keep their value."""
    if value_type in _SCALAR_FORMATS:
        value = reader.unpack(_SCALAR_FORMATS[value_type])
        if value_type == _TYPE_BOOL:
            value = bool(value)
        return {"type": _TYPE_NAMES[value_type], "value": value}
    if value_type == _TYPE_STRING:
        size = reader.length(MAX_STRING_BYTES, "string")
        if size > MAX_KEPT_STRING_BYTES:
            digest = hashlib.sha256()
            remaining = size
            while remaining:
                block = reader.read(min(remaining, 1024 * 1024))
                digest.update(block)
                remaining -= len(block)
            return {"type": "string", "bytes": size, "sha256": digest.hexdigest()}
        return {"type": "string", "bytes": size, "value": reader.read(size).decode("utf-8", errors="replace")}
    if value_type == _TYPE_ARRAY:
        if depth >= MAX_ARRAY_DEPTH:
            raise GGUFError("ERROR_GGUF_ARRAY_TOO_DEEP", f"arrays nested deeper than {MAX_ARRAY_DEPTH}")
        element_type = int(reader.unpack("<I"))
        count = reader.length(MAX_ARRAY_ELEMENTS, "array")
        if element_type in _SCALAR_FORMATS:
            reader.skip(count * struct.calcsize(_SCALAR_FORMATS[element_type]))
        elif element_type == _TYPE_STRING:
            for _ in range(count):
                reader.skip(reader.length(MAX_STRING_BYTES, "string"))
        elif element_type == _TYPE_ARRAY:
            for _ in range(count):
                _read_value(reader, _TYPE_ARRAY, depth + 1)
        else:
            raise GGUFError("ERROR_GGUF_UNKNOWN_TYPE", f"unknown array element type {element_type}")
        return {"type": "array", "element_type": _TYPE_NAMES[element_type], "count": count}
    raise GGUFError("ERROR_GGUF_UNKNOWN_TYPE", f"unknown value type {value_type}")


def read_gguf_metadata(path: Path) -> dict[str, Any]:
    """Return the header counts and a description of every metadata entry. Raises GGUFError on any defect."""
    try:
        with path.open("rb") as handle:
            reader = _Reader(handle)
            if reader.read(4) != GGUF_MAGIC:
                raise GGUFError("ERROR_GGUF_NOT_GGUF", "file does not start with the GGUF magic")
            version = int(reader.unpack("<I"))
            if version not in SUPPORTED_VERSIONS:
                raise GGUFError("ERROR_GGUF_VERSION_UNSUPPORTED", f"GGUF version {version} is not supported")
            tensor_count = int(reader.unpack("<Q"))
            entry_count = reader.length(MAX_METADATA_ENTRIES, "metadata entry count")
            entries: dict[str, dict[str, Any]] = {}
            for _ in range(entry_count):
                key_size = reader.length(MAX_KEY_BYTES, "key")
                key = reader.read(key_size).decode("utf-8", errors="replace")
                if key in entries:
                    raise GGUFError("ERROR_GGUF_DUPLICATE_KEY", key)
                entries[key] = _read_value(reader, int(reader.unpack("<I")))
    except OSError as exc:
        raise GGUFError("ERROR_GGUF_UNREADABLE", type(exc).__name__) from exc
    return {"version": version, "tensor_count": tensor_count, "entries": entries}


def _kept(entries: dict[str, dict[str, Any]], key: str) -> Any:
    entry = entries.get(key)
    return entry.get("value") if entry else None


def _kept_int(entries: dict[str, dict[str, Any]], key: str) -> int | None:
    value = _kept(entries, key)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def summarize_gguf(path: Path) -> dict[str, Any]:
    """The few facts the model store keeps about a GGUF file.

    ``kind`` is ``projector`` for a multimodal projector, ``adapter`` for a LoRA adapter, ``embedding`` for a model
    that declares a pooling type, and ``text`` otherwise. The pooling-type rule is a heuristic, so the store lets the
    operator override the capabilities it implies.
    """
    metadata = read_gguf_metadata(path)
    entries = metadata["entries"]
    architecture = _kept(entries, "general.architecture")
    architecture = architecture if isinstance(architecture, str) and architecture else None
    general_type = _kept(entries, "general.type")
    general_type = general_type if isinstance(general_type, str) and general_type else None
    prefix = f"{architecture}." if architecture else ""
    projector_type = _kept(entries, "clip.projector_type")

    if architecture == "clip" or general_type in {"projector", "mmproj"} or projector_type is not None:
        kind = "projector"
    elif general_type == "adapter":
        kind = "adapter"
    elif prefix and f"{prefix}pooling_type" in entries:
        kind = "embedding"
    else:
        kind = "text"

    template = entries.get(CHAT_TEMPLATE_KEY)
    name = _kept(entries, "general.name")
    return {
        "version": metadata["version"],
        "tensor_count": metadata["tensor_count"],
        "metadata_entry_count": len(entries),
        "kind": kind,
        "architecture": architecture,
        "general_type": general_type,
        "name": name if isinstance(name, str) else None,
        "file_type": _kept_int(entries, "general.file_type"),
        "context_length": _kept_int(entries, f"{prefix}context_length") if prefix else None,
        "embedding_length": _kept_int(entries, f"{prefix}embedding_length") if prefix else None,
        "block_count": _kept_int(entries, f"{prefix}block_count") if prefix else None,
        "projector_type": projector_type if isinstance(projector_type, str) else None,
        "has_chat_template": template is not None and template.get("type") == "string",
        "chat_template_sha256": (
            template.get("sha256") or hashlib.sha256(str(template.get("value", "")).encode("utf-8")).hexdigest()
        )
        if template is not None and template.get("type") == "string"
        else None,
    }
