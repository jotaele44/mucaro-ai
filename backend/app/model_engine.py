"""Supervisor for the built-in model engine: one ``llama-server`` process per loaded model (SD-014).

The engine is a separate process, never a library loaded into Mucaro, so a native crash in it cannot take down the
process that owns the database. Each process

* is the ``llama-server`` resolved by ``local_tools`` (bundled first; a packaged release never uses PATH),
* listens on a loopback address only, on a port this module picks,
* accepts requests only with a random key generated for that one process and handed over in a 0600 file,
* gets none of the ``LLAMA_*`` environment variables of the parent, so nothing outside these arguments can add a
  key or move the listener.

This module starts, health-checks and stops processes and keeps a small registry of them on disk so that a later
start can clean up after a crash. It decides nothing about which model runs when: that is ``model_scheduler``.

Arguments used, as documented for ``llama-server``: ``--model``, ``--host``, ``--port``, ``--api-key-file``,
``--alias``, ``--ctx-size``, ``--embeddings``, ``--no-webui``; readiness is ``GET /health`` (503 while the model
loads, 200 when it is ready).
"""
from __future__ import annotations

import collections
import contextlib
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings, settings
from .local_tools import local_tool_status, resolve_local_tool
from .permission_engine import PermissionEngineError, PermissionRequest
from .permission_engine import require as require_permission
from .utils import file_lock, read_json, utc_now, write_json

ENGINE_TOOL = "llama-server"
ENGINE_HOST = "127.0.0.1"
START_TIMEOUT_ENV = "MUCARO_AI_ENGINE_START_TIMEOUT"
DEFAULT_START_TIMEOUT_SECONDS = 180.0
STOP_GRACE_SECONDS = 5.0
LOG_RING_LINES = 200
_HEALTH_POLL_SECONDS = 0.1


class EngineError(RuntimeError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class EngineInstance:
    """One running engine process. ``api_key`` lives in memory and in the 0600 key file only."""

    instance_id: str
    ref: str
    digest: str
    role: str
    port: int
    api_key: str
    key_file: Path
    process: subprocess.Popen[bytes]
    context_tokens: int | None
    size_bytes: int
    started_at: str
    registry_path: Path
    log: collections.deque[str] = field(default_factory=lambda: collections.deque(maxlen=LOG_RING_LINES))

    @property
    def base_url(self) -> str:
        return f"http://{ENGINE_HOST}:{self.port}/v1"

    @property
    def pid(self) -> int:
        return self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None

    def log_tail(self, lines: int = 20) -> list[str]:
        return list(self.log)[-lines:]


def _engine_dir(cfg: Settings) -> Path:
    return cfg.processed_dir / "engine"


def registry_path(cfg: Settings = settings) -> Path:
    return cfg.processed_dir / "engine_instances.json"


def start_timeout_seconds() -> float:
    try:
        value = float(os.getenv(START_TIMEOUT_ENV) or DEFAULT_START_TIMEOUT_SECONDS)
    except ValueError:
        return DEFAULT_START_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_START_TIMEOUT_SECONDS


def engine_status(cfg: Settings = settings) -> dict[str, Any]:
    """Whether an engine process may be started here, and with which executable. Starts nothing."""
    tool = local_tool_status(ENGINE_TOOL)
    reasons: list[str] = []
    if not tool["available"]:
        reasons.append("ENGINE_BINARY_NOT_FOUND")
    else:
        try:
            _require_spawn(str(tool["path"]), cfg)
        except EngineError as exc:
            reasons.append(f"ENGINE_NOT_PERMITTED:{exc.status}")
    return {
        "status": "ENGINE_AVAILABLE" if not reasons else "ENGINE_UNAVAILABLE",
        "available": not reasons,
        "binary": tool["path"],
        "bundled": tool["bundled"],
        "reasons": reasons,
    }


def _require_spawn(binary: str, cfg: Settings) -> None:
    try:
        require_permission(
            PermissionRequest(capability="subprocess.execute", subject="model_engine", target=binary, origin="operator"),
            cfg=cfg,
        )
    except PermissionEngineError as exc:
        raise EngineError(exc.status, exc.detail) from exc


def _free_loopback_port() -> int:
    # llama-server does not document "--port 0", so a free port is picked here and passed explicitly. Another
    # process can take it before the engine binds; that shows up as a failed start and is retried once.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((ENGINE_HOST, 0))
        return int(probe.getsockname()[1])


def _child_environment() -> dict[str, str]:
    # llama-server reads LLAMA_ARG_* and LLAMA_API_KEY; none of the parent's may reach it.
    return {key: value for key, value in os.environ.items() if not key.upper().startswith("LLAMA_")}


def build_command(
    binary: str, weights: Path, *, port: int, key_file: Path, alias: str, context_tokens: int | None, role: str
) -> list[str]:
    command = [
        binary,
        "--model", str(weights),
        "--host", ENGINE_HOST,
        "--port", str(port),
        "--api-key-file", str(key_file),
        "--alias", alias,
        "--no-webui",
    ]
    if context_tokens:
        command += ["--ctx-size", str(int(context_tokens))]
    if role == "embedding":
        command.append("--embeddings")
    return command


def _write_key_file(cfg: Settings, instance_id: str, api_key: str) -> Path:
    keys = _engine_dir(cfg) / "keys"
    keys.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(keys, 0o700)
    path = keys / f"{instance_id}.key"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(api_key + "\n")
    return path


def _pump_output(process: subprocess.Popen[bytes], ring: collections.deque[str]) -> None:
    stream = process.stdout
    if stream is None:
        return
    with contextlib.suppress(OSError, ValueError):
        for raw in stream:
            ring.append(raw.decode("utf-8", errors="replace").rstrip()[:500])


def _health(port: int, timeout: float = 1.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{ENGINE_HOST}:{port}/health", timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _registry_update(path: Path, mutate: Any) -> None:
    with file_lock(path):
        data = read_json(path, {"instances": []})
        if not isinstance(data, dict) or not isinstance(data.get("instances"), list):
            data = {"instances": []}
        mutate(data["instances"])
        write_json(path, data)


def _register(instance: EngineInstance, binary: str) -> None:
    row = {
        "instance_id": instance.instance_id,
        "pid": instance.pid,
        "supervisor_pid": os.getpid(),
        "port": instance.port,
        "ref": instance.ref,
        "digest": instance.digest,
        "role": instance.role,
        "binary": binary,
        "key_file": str(instance.key_file),
        "size_bytes": instance.size_bytes,
        "started_at": instance.started_at,
    }
    _registry_update(instance.registry_path, lambda rows: rows.append(row))


def _unregister(path: Path, instance_id: str) -> None:
    def drop(rows: list[dict[str, Any]]) -> None:
        rows[:] = [row for row in rows if not (isinstance(row, dict) and row.get("instance_id") == instance_id)]

    with contextlib.suppress(OSError, ValueError):
        _registry_update(path, drop)


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        with contextlib.suppress(OSError):
            process.terminate()
        try:
            process.wait(STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(STOP_GRACE_SECONDS)
    if process.stdout is not None:
        with contextlib.suppress(OSError):
            process.stdout.close()


def start_instance(
    ref: str,
    weights: Path,
    *,
    digest: str,
    size_bytes: int,
    role: str = "text",
    context_tokens: int | None = None,
    cfg: Settings = settings,
    start_timeout: float | None = None,
) -> EngineInstance:
    """Start one engine process for a model file and return once it reports ready."""
    binary = resolve_local_tool(ENGINE_TOOL)
    if not binary:
        raise EngineError("ERROR_ENGINE_BINARY_NOT_FOUND", "The built-in model engine (llama-server) is not available in this Mucaro runtime.")
    _require_spawn(binary, cfg)
    if not weights.is_file():
        raise EngineError("ERROR_ENGINE_MODEL_FILE_MISSING", ref)
    deadline_seconds = start_timeout if start_timeout is not None else start_timeout_seconds()
    last = EngineError("ERROR_ENGINE_START_FAILED", ref)
    for _attempt in range(2):
        try:
            return _start_once(
                binary, ref, weights, digest=digest, size_bytes=size_bytes, role=role,
                context_tokens=context_tokens, cfg=cfg, start_timeout=deadline_seconds,
            )
        except EngineError as exc:
            last = exc
            if exc.status != "ERROR_ENGINE_START_FAILED":
                break
    raise last


def _start_once(
    binary: str, ref: str, weights: Path, *, digest: str, size_bytes: int, role: str,
    context_tokens: int | None, cfg: Settings, start_timeout: float,
) -> EngineInstance:
    instance_id = secrets.token_hex(8)
    api_key = secrets.token_urlsafe(32)
    key_file = _write_key_file(cfg, instance_id, api_key)
    port = _free_loopback_port()
    command = build_command(binary, weights, port=port, key_file=key_file, alias=ref, context_tokens=context_tokens, role=role)
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=_child_environment(),
            cwd=str(_engine_dir(cfg)),
        )
    except OSError as exc:
        with contextlib.suppress(OSError):
            key_file.unlink()
        raise EngineError("ERROR_ENGINE_START_FAILED", f"{type(exc).__name__} starting the model engine") from exc
    instance = EngineInstance(
        instance_id=instance_id, ref=ref, digest=digest, role=role, port=port, api_key=api_key, key_file=key_file,
        process=process, context_tokens=context_tokens, size_bytes=size_bytes, started_at=utc_now(),
        registry_path=registry_path(cfg),
    )
    threading.Thread(target=_pump_output, args=(process, instance.log), name=f"mucaro-engine-log-{instance_id}", daemon=True).start()
    # Registered before it is ready, so a supervisor that dies during a long model load still leaves a trace.
    _register(instance, binary)
    deadline = time.monotonic() + start_timeout
    while True:
        if process.poll() is not None:
            tail = " | ".join(instance.log_tail(5))
            stop_instance(instance)
            raise EngineError(
                "ERROR_ENGINE_START_FAILED",
                f"The model engine exited with code {process.returncode} while loading {ref}." + (f" Last output: {tail}" if tail else ""),
            )
        if _health(port):
            return instance
        if time.monotonic() >= deadline:
            stop_instance(instance)
            raise EngineError("ERROR_ENGINE_START_TIMEOUT", f"The model engine did not become ready for {ref} within {start_timeout:.0f} seconds.")
        time.sleep(_HEALTH_POLL_SECONDS)


def stop_instance(instance: EngineInstance) -> None:
    """Stop the process, delete its key file and drop it from the registry. Safe to call twice."""
    _terminate(instance.process)
    with contextlib.suppress(OSError):
        instance.key_file.unlink()
    _unregister(instance.registry_path, instance.instance_id)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) terminates the process on Windows, so ask the kernel instead.
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _command_line(pid: int) -> str | None:
    """The command line of a process, or None when it cannot be read. Used only to recognise our own engines."""
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.is_file():
        try:
            return proc.read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace")
        except OSError:
            return None
    ps = Path("/bin/ps")
    if not ps.is_file():
        return None
    try:
        result = subprocess.run(
            [str(ps), "-p", str(int(pid)), "-o", "args="], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _is_recorded_engine(row: dict[str, Any]) -> bool:
    # A process id can be reused. The key file path is unique to one start, so its presence on the command line
    # proves the process is the engine this row describes.
    key_file = str(row.get("key_file") or "")
    command = _command_line(int(row.get("pid") or 0))
    return bool(key_file) and command is not None and key_file in command


def list_registered(cfg: Settings = settings) -> list[dict[str, Any]]:
    """Registry rows with liveness added. Read-only; includes engines owned by other Mucaro processes."""
    data = read_json(registry_path(cfg), {"instances": []})
    rows = data.get("instances") if isinstance(data, dict) else None
    result: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        pid = int(row.get("pid") or 0)
        supervisor = int(row.get("supervisor_pid") or 0)
        public = {key: value for key, value in row.items() if key != "key_file"}
        public["alive"] = _pid_alive(pid)
        public["supervisor_alive"] = _pid_alive(supervisor)
        public["owned_by_this_process"] = supervisor == os.getpid()
        result.append(public)
    return result


def _kill_pid(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while time.monotonic() < deadline and _pid_alive(pid):
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)
        time.sleep(0.05)
    if _pid_alive(pid) and sys.platform != "win32":
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def reap_registered(cfg: Settings = settings, *, include_live_supervisors: bool = False) -> dict[str, Any]:
    """Stop engines left behind by a Mucaro process that no longer exists, and clear their rows.

    With ``include_live_supervisors`` (the operator's ``mucaro engine stop``) engines of a running Mucaro are
    stopped too; that Mucaro starts a fresh one on its next request. An engine is only ever signalled after its
    command line has been matched to its registry row; a row that cannot be matched is dropped, never signalled.
    """
    path = registry_path(cfg)
    if not path.exists():
        return {"status": "ENGINE_REAP_OK", "stopped": [], "cleared": [], "kept": []}
    try:
        require_engine = resolve_local_tool(ENGINE_TOOL) or ENGINE_TOOL
        _require_spawn(require_engine, cfg)
    except EngineError as exc:
        return {"status": exc.status, "stopped": [], "cleared": [], "kept": []}
    stopped: list[str] = []
    cleared: list[str] = []
    kept: list[str] = []

    def sweep(rows: list[dict[str, Any]]) -> None:
        remaining: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            instance_id = str(row.get("instance_id") or "")
            pid = int(row.get("pid") or 0)
            supervisor = int(row.get("supervisor_pid") or 0)
            mine = supervisor == os.getpid()
            if mine or (_pid_alive(supervisor) and not include_live_supervisors):
                remaining.append(row)
                kept.append(instance_id)
                continue
            if _pid_alive(pid) and _is_recorded_engine(row):
                _kill_pid(pid)
                stopped.append(instance_id)
            else:
                cleared.append(instance_id)
            key_file = row.get("key_file")
            if isinstance(key_file, str) and key_file:
                with contextlib.suppress(OSError):
                    Path(key_file).unlink()
        rows[:] = remaining

    _registry_update(path, sweep)
    return {"status": "ENGINE_REAP_OK", "stopped": stopped, "cleared": cleared, "kept": kept}
