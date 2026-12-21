"""The saved on/off switch of the model API (SD-016), set from Settings and read when the service starts.

``processed/model_api_settings.json`` holds whether the model API should be on and on which port. A command-line
flag or ``MUCARO_AI_MODEL_API`` still turns it on whatever is saved here. This module is used by the Mucaro service,
never by the model API application itself.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from . import model_api
from .config import Settings, settings
from .governance_audit import GovernanceAuditError, record_governance_event

SETTINGS_FILE_NAME = "model_api_settings.json"
SCHEMA_VERSION = "mucaro-model-api-settings/1.0"
# Set by ``mucaro serve --reload``: the service then runs in a child process that is replaced on every change.
RELOAD_ENV = "MUCARO_AI_SERVE_RELOAD"
MIN_PORT = 1024


class ModelApiSettingsError(ValueError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def settings_path(cfg: Settings = settings) -> Path:
    return cfg.processed_dir / SETTINGS_FILE_NAME


def _valid_port(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and MIN_PORT <= value < 65536


def load(cfg: Settings = settings) -> dict[str, Any]:
    """The saved switch. A missing or unreadable file means off, on the configured port."""
    try:
        payload = json.loads(settings_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    port = payload.get("port")
    return {"enabled": payload.get("enabled") is True, "port": port if _valid_port(port) else model_api.configured_port()}


def _save(cfg: Settings, enabled: bool, port: int) -> None:
    path = settings_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": SCHEMA_VERSION, "enabled": enabled, "port": port}, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp)
        raise


def under_reload() -> bool:
    return (os.getenv(RELOAD_ENV) or "").strip() == "1"


def apply(enabled: bool, port: int | None = None, cfg: Settings = settings, *, actor: str = "user") -> dict[str, Any]:
    """Turn the model API on or off now and save that choice. A start that fails changes nothing that was saved."""
    saved = load(cfg)
    wanted = saved["port"] if port is None else port
    if not _valid_port(wanted):
        raise ModelApiSettingsError("ERROR_MODEL_API_PORT_INVALID", f"The port must be a number from {MIN_PORT} to 65535.")
    if enabled:
        if under_reload():
            raise ModelApiSettingsError("ERROR_MODEL_API_NOT_WITH_RELOAD", "The model API cannot run while Mucaro was started with --reload.")
        try:
            model_api.CONTROL.start(cfg, port=wanted)
        except model_api.ModelApiListenerError as exc:
            raise ModelApiSettingsError(exc.status, exc.detail) from exc
    else:
        model_api.CONTROL.stop()
    _save(cfg, enabled, wanted)
    if enabled != saved["enabled"] or wanted != saved["port"]:
        with contextlib.suppress(GovernanceAuditError, OSError, ValueError):
            record_governance_event("MODEL_API_ENABLED" if enabled else "MODEL_API_DISABLED", actor, {"port": wanted}, cfg)
    return describe(cfg)


def start_if_saved(cfg: Settings = settings) -> model_api.ModelApiListener | None:
    """Start the model API when the saved switch is on. Used at service start; raises ``ModelApiListenerError``."""
    saved = load(cfg)
    if not saved["enabled"] or under_reload():
        return None
    return model_api.CONTROL.start(cfg, port=saved["port"])


def describe(cfg: Settings = settings) -> dict[str, Any]:
    saved = load(cfg)
    state = model_api.CONTROL.status()
    port = state["port"] or saved["port"]
    address = f"http://{state['host']}:{port}"
    available, reason = True, None
    if cfg.distribution_channel == model_api.MAC_APP_STORE_DISTRIBUTION_CHANNEL:
        available, reason = False, "ERROR_MODEL_API_NOT_PERMITTED"
    elif under_reload():
        available, reason = False, "ERROR_MODEL_API_NOT_WITH_RELOAD"
    return {
        "status": "MODEL_API_LISTENING" if state["listening"] else "MODEL_API_OFF",
        "listening": state["listening"],
        "enabled": saved["enabled"],
        "port": port,
        "address": address,
        "openai_base_url": f"{address}/v1",
        "ollama_base_url": address,
        "available": available,
        "unavailable_reason": reason,
        "error": state["error"],
    }
