"""Keys for the model API listener (SD-016).

A key is ``mk-<id>-<secret>``. Only a SHA-256 of the secret is stored, so a key can be shown once, when it is
created, and never again. The secret is 32 random bytes, so a plain hash is enough (there is nothing to guess).
These keys open the model API only: the Mucaro service does not accept them, and the model API does not accept the
operator token.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings, settings
from .governance_audit import GovernanceAuditError, record_governance_event
from .utils import file_lock, utc_now

KEYS_FILE_NAME = "model_api_keys.json"
KEYS_SCHEMA_VERSION = "mucaro-model-api-keys/1.0"
KEY_PREFIX = "mk"
SCOPE_INFERENCE = "inference"
SCOPE_MANAGE = "manage"
KEY_SCOPES = (SCOPE_INFERENCE, SCOPE_MANAGE)
MAX_KEYS = 64
LAST_USED_WRITE_INTERVAL_SECONDS = 60.0

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_KEY = re.compile(r"^mk-([a-f0-9]{12})-([A-Za-z0-9_-]{43})$")
_last_used_written: dict[tuple[str, str], float] = {}
_last_used_lock = threading.Lock()


class ModelApiKeyError(ValueError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def keys_path(cfg: Settings = settings) -> Path:
    return cfg.processed_dir / KEYS_FILE_NAME


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _read(cfg: Settings) -> list[dict[str, Any]]:
    path = keys_path(cfg)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise ModelApiKeyError("ERROR_MODEL_API_KEYS_UNREADABLE", f"{path.name} cannot be read: {exc}") from exc
    rows = payload.get("keys") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ModelApiKeyError("ERROR_MODEL_API_KEYS_UNREADABLE", f"{path.name} does not hold a list of keys.")
    return rows


def _write(cfg: Settings, rows: list[dict[str, Any]]) -> None:
    path = keys_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": KEYS_SCHEMA_VERSION, "keys": rows}, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "scopes": list(row.get("scopes") or []),
        "created_at": row.get("created_at"),
        "last_used_at": row.get("last_used_at"),
        "revoked_at": row.get("revoked_at"),
        "active": not row.get("revoked_at"),
    }


def _audit(event: str, actor: str, row: dict[str, Any], cfg: Settings) -> None:
    # The audit record names the key by id only. A failure to write it does not undo the change.
    with contextlib.suppress(GovernanceAuditError, OSError, ValueError):
        record_governance_event(event, actor, {"key_id": row["id"], "name": row["name"], "scopes": list(row["scopes"])}, cfg)


def create_key(name: str, scopes: list[str] | tuple[str, ...] | None = None, cfg: Settings = settings, *, actor: str = "user") -> dict[str, Any]:
    """Create a key and return it. The returned ``key`` string is the only copy of the secret."""
    label = str(name or "").strip()
    if not _NAME.match(label):
        raise ModelApiKeyError(
            "ERROR_MODEL_API_KEY_NAME_INVALID", "A key name is 1 to 64 letters, digits, spaces, dots, dashes or underscores."
        )
    wanted = list(dict.fromkeys(scopes or [SCOPE_INFERENCE]))
    unknown = [scope for scope in wanted if scope not in KEY_SCOPES]
    if unknown:
        raise ModelApiKeyError("ERROR_MODEL_API_KEY_SCOPE_UNKNOWN", f"Unknown scope: {', '.join(unknown)}. Scopes: {', '.join(KEY_SCOPES)}.")
    cfg.ensure_dirs()
    with file_lock(keys_path(cfg)):
        rows = _read(cfg)
        active = [row for row in rows if not row.get("revoked_at")]
        if len(active) >= MAX_KEYS:
            raise ModelApiKeyError("ERROR_MODEL_API_KEY_LIMIT", f"There are already {MAX_KEYS} active keys. Revoke one first.")
        if any(row.get("name") == label for row in active):
            raise ModelApiKeyError("ERROR_MODEL_API_KEY_NAME_IN_USE", f"An active key is already named {label}.")
        taken = {row.get("id") for row in rows}
        key_id = secrets.token_hex(6)
        while key_id in taken:
            key_id = secrets.token_hex(6)
        secret = secrets.token_urlsafe(32)
        row = {
            "id": key_id,
            "name": label,
            "scopes": wanted,
            "secret_sha256": _digest(secret),
            "created_at": utc_now(),
            "last_used_at": None,
            "revoked_at": None,
        }
        rows.append(row)
        _write(cfg, rows)
    _audit("MODEL_API_KEY_CREATED", actor, row, cfg)
    return {"status": "MODEL_API_KEY_CREATED", "key": f"{KEY_PREFIX}-{key_id}-{secret}", "record": _public(row)}


def list_keys(cfg: Settings = settings) -> dict[str, Any]:
    rows = _read(cfg)
    return {"status": "MODEL_API_KEYS_LISTED", "keys": [_public(row) for row in rows]}


def revoke_key(key_id: str, cfg: Settings = settings, *, actor: str = "user") -> dict[str, Any]:
    wanted = str(key_id or "").strip()
    with file_lock(keys_path(cfg)):
        rows = _read(cfg)
        row = next((item for item in rows if item.get("id") == wanted), None)
        if row is None:
            raise ModelApiKeyError("ERROR_MODEL_API_KEY_NOT_FOUND", f"No key has the id {wanted}.")
        if row.get("revoked_at"):
            return {"status": "MODEL_API_KEY_ALREADY_REVOKED", "record": _public(row)}
        row["revoked_at"] = utc_now()
        _write(cfg, rows)
    _audit("MODEL_API_KEY_REVOKED", actor, row, cfg)
    return {"status": "MODEL_API_KEY_REVOKED", "record": _public(row)}


def _touch(cfg: Settings, key_id: str) -> None:
    """Record that a key was used, at most once a minute per key, without ever failing the request."""
    marker = (str(keys_path(cfg)), key_id)
    now = time.monotonic()
    with _last_used_lock:
        if now - _last_used_written.get(marker, float("-inf")) < LAST_USED_WRITE_INTERVAL_SECONDS:
            return
        _last_used_written[marker] = now
    with contextlib.suppress(ModelApiKeyError, OSError), file_lock(keys_path(cfg)):
        rows = _read(cfg)
        for row in rows:
            if row.get("id") == key_id and not row.get("revoked_at"):
                row["last_used_at"] = utc_now()
                _write(cfg, rows)
                break


def verify_key(presented: str | None, cfg: Settings = settings) -> dict[str, Any] | None:
    """The public record of the active key that ``presented`` is, or None.

    The file is read on every call, so a key revoked from the command line stops working at the next request.
    """
    match = _KEY.match(str(presented or "").strip())
    if match is None:
        return None
    key_id, secret = match.groups()
    try:
        rows = _read(cfg)
    except ModelApiKeyError:
        return None
    presented_digest = _digest(secret)
    found: dict[str, Any] | None = None
    for row in rows:
        # Every row is compared, so the time taken does not depend on which id was sent.
        same = hmac.compare_digest(str(row.get("secret_sha256") or ""), presented_digest)
        if same and row.get("id") == key_id and not row.get("revoked_at"):
            found = row
    if found is None:
        return None
    _touch(cfg, key_id)
    return _public(found)
