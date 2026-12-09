"""Decides which models the built-in engine keeps loaded (SD-014).

A caller takes a lease on a model for the length of one request. The scheduler starts an engine process for it if
none is running, counts the leases, and after the last one is returned keeps the model loaded for a keep-alive
period so the next question does not pay the load time again.

Rules, in the order they are applied when a model has to be loaded:

1. A model whose weights are larger than the memory budget is refused (``ERROR_ENGINE_MODEL_TOO_LARGE``). The
   budget is a fraction of physical memory; the estimate is the size of the weights plus a fixed allowance. It is
   an estimate: it does not know the context size the engine will allocate or what else is using memory.
2. At most ``MUCARO_AI_ENGINE_MAX_LOADED`` models (default 1) are loaded. To make room, idle models are unloaded,
   least recently used first. A model with a lease is never unloaded; if none can be, the request is refused
   (``ERROR_ENGINE_BUSY``).
3. A loaded model whose process has died is started again once. A second death in the same request is reported
   (``ERROR_ENGINE_CRASHED``).

State is per process. Another Mucaro process on the same data directory has its own scheduler; the registry file in
``model_engine`` is what lets one clean up after another that died.
"""
from __future__ import annotations

import atexit
import contextlib
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import model_engine, model_store
from .config import Settings, settings
from .model_engine import EngineError, EngineInstance
from .model_store import ModelStoreError

KEEP_ALIVE_ENV = "MUCARO_AI_ENGINE_KEEP_ALIVE"
MAX_LOADED_ENV = "MUCARO_AI_ENGINE_MAX_LOADED"
MEMORY_BYTES_ENV = "MUCARO_AI_ENGINE_MEMORY_BYTES"
MEMORY_FRACTION_ENV = "MUCARO_AI_ENGINE_MEMORY_FRACTION"
CONTEXT_ENV = "MUCARO_AI_ENGINE_CONTEXT"

DEFAULT_KEEP_ALIVE_SECONDS = 300.0
DEFAULT_MAX_LOADED = 1
DEFAULT_MEMORY_FRACTION = 0.75
DEFAULT_CONTEXT_TOKENS = 8192
# Added to the size of the weights: context buffers and the process itself.
MEMORY_OVERHEAD_BYTES = 768 * 1024 * 1024
_REAPER_INTERVAL_SECONDS = 5.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def keep_alive_seconds() -> float:
    """Seconds an idle model stays loaded. 0 unloads at once; a negative value never unloads."""
    return _env_float(KEEP_ALIVE_ENV, DEFAULT_KEEP_ALIVE_SECONDS)


def max_loaded() -> int:
    try:
        return max(1, int(os.getenv(MAX_LOADED_ENV) or DEFAULT_MAX_LOADED))
    except ValueError:
        return DEFAULT_MAX_LOADED


def physical_memory_bytes() -> int | None:
    override = os.getenv(MEMORY_BYTES_ENV)
    if override:
        with contextlib.suppress(ValueError):
            return max(0, int(override))
    try:
        return int(os.sysconf("SC_PAGE_SIZE")) * int(os.sysconf("SC_PHYS_PAGES"))
    except (AttributeError, OSError, ValueError):
        return None


def memory_budget_bytes() -> int | None:
    total = physical_memory_bytes()
    if total is None:
        return None
    fraction = _env_float(MEMORY_FRACTION_ENV, DEFAULT_MEMORY_FRACTION)
    return int(total * min(max(fraction, 0.05), 1.0))


def estimated_memory_bytes(size_bytes: int) -> int:
    return int(size_bytes) + MEMORY_OVERHEAD_BYTES


def context_tokens_for(manifest: dict[str, Any]) -> int:
    """Context size the engine is started with: the configured ceiling, or the model's own limit if smaller."""
    try:
        ceiling = max(256, int(os.getenv(CONTEXT_ENV) or DEFAULT_CONTEXT_TOKENS))
    except ValueError:
        ceiling = DEFAULT_CONTEXT_TOKENS
    trained = manifest.get("gguf", {}).get("context_length")
    return min(ceiling, int(trained)) if isinstance(trained, int) and trained > 0 else ceiling


@dataclass
class _Loaded:
    instance: EngineInstance
    leases: int = 0
    last_used: float = 0.0
    expires_at: float | None = None


class EngineScheduler:
    def __init__(self) -> None:
        self._state = threading.Lock()
        # Held for a whole load, so two requests never start two engines for one model or overrun max_loaded.
        self._loading = threading.Lock()
        self._loaded: dict[tuple[str, str], _Loaded] = {}
        self._reaper: threading.Thread | None = None
        self._closed = False

    # -- keys and descriptions --------------------------------------------------------------------

    @staticmethod
    def _describe(ref: str, cfg: Settings) -> tuple[tuple[str, str], dict[str, Any], Path, str]:
        try:
            manifest = model_store.load_manifest(ref, cfg)
            role = "embedding" if manifest["capabilities"] == ["embedding.generate"] else "text"
            weights = model_store.blob_path_for(manifest["ref"], "weights", cfg)
        except ModelStoreError as exc:
            raise EngineError(exc.status, exc.detail) from exc
        key = (str(model_store.models_dir(cfg)), f"{manifest['manifest_sha256']}:{role}")
        return key, manifest, weights, role

    # -- loading and unloading --------------------------------------------------------------------

    def _expire_locked(self, now: float) -> list[EngineInstance]:
        expired = [
            key for key, entry in self._loaded.items()
            if entry.leases == 0 and (not entry.instance.alive() or (entry.expires_at is not None and entry.expires_at <= now))
        ]
        return [self._loaded.pop(key).instance for key in expired]

    def expire(self) -> int:
        """Unload models whose keep-alive has run out. Called by the reaper and before every load."""
        with self._state:
            gone = self._expire_locked(time.monotonic())
        for instance in gone:
            model_engine.stop_instance(instance)
        return len(gone)

    def _make_room(self, incoming_bytes: int, ref: str) -> None:
        budget = memory_budget_bytes()
        if budget is not None and estimated_memory_bytes(incoming_bytes) > budget:
            raise EngineError(
                "ERROR_ENGINE_MODEL_TOO_LARGE",
                f"{ref} needs about {estimated_memory_bytes(incoming_bytes) // (1024 * 1024)} MB and the engine's memory budget is {budget // (1024 * 1024)} MB.",
            )
        limit = max_loaded()
        while True:
            with self._state:
                used = sum(estimated_memory_bytes(entry.instance.size_bytes) for entry in self._loaded.values())
                over_count = len(self._loaded) >= limit
                over_memory = budget is not None and used + estimated_memory_bytes(incoming_bytes) > budget
                if not (over_count or over_memory):
                    return
                idle = sorted((entry.last_used, key) for key, entry in self._loaded.items() if entry.leases == 0)
                if not idle:
                    raise EngineError("ERROR_ENGINE_BUSY", f"Another model is in use and {ref} cannot be loaded beside it.")
                victim = self._loaded.pop(idle[0][1]).instance
            model_engine.stop_instance(victim)

    def _ensure_loaded(self, ref: str, cfg: Settings) -> tuple[tuple[str, str], _Loaded]:
        key, manifest, weights, role = self._describe(ref, cfg)
        with self._loading:
            self.expire()
            with self._state:
                if self._closed:
                    raise EngineError("ERROR_ENGINE_SHUTTING_DOWN", "Mucaro is shutting down.")
                entry = self._loaded.get(key)
                if entry is not None and entry.instance.alive():
                    entry.leases += 1
                    entry.expires_at = None
                    entry.last_used = time.monotonic()
                    return key, entry
                dead = self._loaded.pop(key).instance if entry is not None else None
            if dead is not None:
                model_engine.stop_instance(dead)
            size = sum(int(layer["size"]) for layer in manifest["layers"])
            self._make_room(size, manifest["ref"])
            instance = model_engine.start_instance(
                manifest["ref"], weights, digest=manifest["layers"][0]["digest"], size_bytes=size, role=role,
                context_tokens=context_tokens_for(manifest), cfg=cfg,
            )
            entry = _Loaded(instance=instance, leases=1, last_used=time.monotonic())
            with self._state:
                if self._closed:
                    closing = True
                else:
                    closing = False
                    self._loaded[key] = entry
            if closing:
                model_engine.stop_instance(instance)
                raise EngineError("ERROR_ENGINE_SHUTTING_DOWN", "Mucaro is shutting down.")
            self._start_reaper()
            return key, entry

    def _release(self, key: tuple[str, str], entry: _Loaded) -> None:
        keep = keep_alive_seconds()
        stop: EngineInstance | None = None
        with self._state:
            entry.leases = max(0, entry.leases - 1)
            entry.last_used = time.monotonic()
            if entry.leases == 0:
                if keep == 0 or not entry.instance.alive():
                    if self._loaded.get(key) is entry:
                        del self._loaded[key]
                    stop = entry.instance
                else:
                    entry.expires_at = None if keep < 0 else time.monotonic() + keep
        if stop is not None:
            model_engine.stop_instance(stop)

    @contextlib.contextmanager
    def lease(self, ref: str, cfg: Settings = settings) -> Iterator[EngineInstance]:
        """Hold a model loaded for one request."""
        key, entry = self._ensure_loaded(ref, cfg)
        try:
            yield entry.instance
        finally:
            self._release(key, entry)

    def restart(self, ref: str, cfg: Settings = settings) -> None:
        """Drop a model's dead process so the next lease starts a new one. Does nothing while it is alive."""
        key, *_ = self._describe(ref, cfg)
        with self._state:
            entry = self._loaded.get(key)
            if entry is None or entry.instance.alive():
                return
            del self._loaded[key]
        model_engine.stop_instance(entry.instance)

    def load(self, ref: str, cfg: Settings = settings) -> dict[str, Any]:
        with self.lease(ref, cfg) as instance:
            loaded = instance.ref
        return {"status": "ENGINE_MODEL_LOADED", "model": loaded, "loaded": self.ps(cfg)["loaded"]}

    def unload(self, ref: str | None = None, cfg: Settings = settings) -> dict[str, Any]:
        """Unload one model, or every idle model when no name is given. A model in use is left alone."""
        wanted = self._describe(ref, cfg)[0] if ref else None
        if wanted is not None:
            with self._state:
                if wanted not in self._loaded:
                    raise EngineError("ERROR_ENGINE_MODEL_NOT_LOADED", str(ref))
        stopped: list[EngineInstance] = []
        in_use: list[str] = []
        with self._state:
            for key in [key for key in self._loaded if wanted is None or key == wanted]:
                entry = self._loaded[key]
                if entry.leases > 0:
                    in_use.append(entry.instance.ref)
                    continue
                stopped.append(self._loaded.pop(key).instance)
        for instance in stopped:
            model_engine.stop_instance(instance)
        if wanted is not None and in_use:
            raise EngineError("ERROR_ENGINE_BUSY", f"{in_use[0]} is answering a request.")
        return {"status": "ENGINE_MODEL_UNLOADED", "unloaded": [instance.ref for instance in stopped], "in_use": in_use}

    def ps(self, cfg: Settings = settings) -> dict[str, Any]:
        now = time.monotonic()
        store = str(model_store.models_dir(cfg))
        with self._state:
            rows = [
                {
                    "model": entry.instance.ref,
                    "digest": entry.instance.digest,
                    "role": entry.instance.role,
                    "pid": entry.instance.pid,
                    "alive": entry.instance.alive(),
                    "size_bytes": entry.instance.size_bytes,
                    "context_tokens": entry.instance.context_tokens,
                    "in_use": entry.leases,
                    "started_at": entry.instance.started_at,
                    "unloads_in_seconds": None if entry.expires_at is None else max(0, round(entry.expires_at - now)),
                }
                for key, entry in self._loaded.items()
                if key[0] == store
            ]
        return {
            "status": "ENGINE_PS_OK",
            "loaded": rows,
            "max_loaded": max_loaded(),
            "keep_alive_seconds": keep_alive_seconds(),
            "memory_budget_bytes": memory_budget_bytes(),
        }

    # -- lifecycle --------------------------------------------------------------------------------

    def _start_reaper(self) -> None:
        with self._state:
            if self._reaper is not None and self._reaper.is_alive():
                return
            self._reaper = threading.Thread(target=self._reap_forever, name="mucaro-engine-reaper", daemon=True)
            self._reaper.start()

    def _reap_forever(self) -> None:
        while True:
            time.sleep(_REAPER_INTERVAL_SECONDS)
            with self._state:
                if self._closed or not self._loaded:
                    self._reaper = None
                    return
            with contextlib.suppress(Exception):
                self.expire()

    def shutdown(self) -> int:
        """Stop every engine this process started, in use or not. Later leases are refused until reopen()."""
        with self._state:
            self._closed = True
            instances = [entry.instance for entry in self._loaded.values()]
            self._loaded.clear()
        for instance in instances:
            model_engine.stop_instance(instance)
        return len(instances)

    def reopen(self) -> None:
        with self._state:
            self._closed = False


SCHEDULER = EngineScheduler()


def lease(ref: str, cfg: Settings = settings) -> contextlib.AbstractContextManager[EngineInstance]:
    return SCHEDULER.lease(ref, cfg)


def shutdown_all() -> int:
    """Stop every engine of this process. Registered with atexit; also called by the shells on close."""
    return SCHEDULER.shutdown()


atexit.register(shutdown_all)
