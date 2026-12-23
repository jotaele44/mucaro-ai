"""Model API for other applications (SD-016): OpenAI-compatible endpoints on their own loopback listener.

The Ollama-format endpoints on the same listener are in ``model_api_ollama.py`` and use the pieces defined here.

This is a second, separate web application. It is off unless the operator starts it (``mucaro serve --model-api`` or
``MUCARO_AI_MODEL_API=1``), listens on loopback only, and needs one of its own keys on every request except
``/health``. It forwards a request to the built-in engine for a model in the model store and relays the reply. It
adds no prompt and reads nothing else: this module must not import the source, memory, tool, conversation, retrieval
or database modules (``backend/tests/test_model_api.py`` checks that).

It runs inside the Mucaro service process because loaded models belong to that process's scheduler.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import socket
import subprocess
import threading
import time
from datetime import datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import model_api_keys, model_scheduler, model_store
from .auth import _header, _hostname, _is_loopback_hostname, _peer_is_loopback_address
from .config import Settings, settings
from .distribution_policy import MAC_APP_STORE_DISTRIBUTION_CHANNEL
from .http_guards import SecurityHeadersMiddleware
from .model_engine import ENGINE_HOST, EngineError
from .model_store import ModelStoreError
from .permission_engine import PermissionEngineError, PermissionRequest, require as require_permission

ENABLE_ENV = "MUCARO_AI_MODEL_API"
PORT_ENV = "MUCARO_AI_MODEL_API_PORT"
MAX_BODY_ENV = "MUCARO_AI_MODEL_API_MAX_BODY_BYTES"
TIMEOUT_ENV = "MUCARO_AI_MODEL_API_TIMEOUT_SECONDS"
LISTEN_HOST = "127.0.0.1"
DEFAULT_PORT = 11435
DEFAULT_MAX_BODY_BYTES = 16 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 600.0
MAX_BUFFERED_REPLY_BYTES = 64 * 1024 * 1024
STREAM_READ_BYTES = 65536
PUBLIC_PATHS = frozenset({"/health"})
# Every route this application has. The isolation test compares the live route table with this set.
ROUTES = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/v1/models"),
        ("GET", "/v1/models/{model:path}"),
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/completions"),
        ("POST", "/v1/embeddings"),
        # Ollama's own format (model_api_ollama.py).
        ("GET", "/api/version"),
        ("GET", "/api/tags"),
        ("GET", "/api/ps"),
        ("POST", "/api/show"),
        ("POST", "/api/chat"),
        ("POST", "/api/generate"),
        ("POST", "/api/embed"),
        ("POST", "/api/copy"),
        ("DELETE", "/api/delete"),
        ("POST", "/api/pull"),
        ("POST", "/api/create"),
        ("POST", "/api/push"),
    }
)
# Routes that change the model store. They need a key with the 'manage' scope; every other route needs 'inference'.
MANAGE_ROUTES = frozenset({("POST", "/api/copy"), ("DELETE", "/api/delete")})
OLLAMA_PREFIX = "/api/"


class ModelApiError(Exception):
    """A refusal, answered in the shape OpenAI clients read: ``{"error": {"message", "type", "code"}}``."""

    def __init__(self, http_status: int, status: str, detail: str, *, kind: str = "invalid_request_error", code: str | None = None) -> None:
        super().__init__(detail)
        self.http_status = http_status
        self.status = status
        self.detail = detail
        self.kind = kind
        self.code = code or status


def _error_body(status: str, detail: str, kind: str, code: str | None = None) -> dict[str, Any]:
    return {"error": {"message": detail, "type": kind, "param": None, "code": code or status, "mucaro_status": status}}


def _error_body_for(path: str, status: str, detail: str, kind: str, code: str | None = None) -> dict[str, Any]:
    """The refusal in the shape the caller's format uses: Ollama's ``{"error": "..."}`` under /api/, OpenAI's elsewhere."""
    if path.startswith(OLLAMA_PREFIX):
        return {"error": detail, "mucaro_status": status}
    return _error_body(status, detail, kind, code)


def _error_response(exc: ModelApiError, path: str = "") -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if exc.http_status == 401 else None
    return JSONResponse(_error_body_for(path, exc.status, exc.detail, exc.kind, exc.code), status_code=exc.http_status, headers=headers)


def enabled_by_environment() -> bool:
    return (os.getenv(ENABLE_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}


def configured_port() -> int:
    raw = (os.getenv(PORT_ENV) or "").strip()
    try:
        port = int(raw) if raw else DEFAULT_PORT
    except ValueError:
        return DEFAULT_PORT
    return port if 0 < port < 65536 else DEFAULT_PORT


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name) or default)
    except ValueError:
        return default
    return value if value > 0 else default


def max_body_bytes() -> int:
    return int(_env_number(MAX_BODY_ENV, DEFAULT_MAX_BODY_BYTES))


def upstream_timeout_seconds() -> float:
    return _env_number(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS)


# -- the gate: loopback only, never cross-site, a key on everything but /health ---------------------------


class ModelApiGateMiddleware:
    """Pure ASGI gate in front of every route, including ones that do not exist."""

    def __init__(self, app: object, cfg: Settings) -> None:
        self.app = app
        self.cfg = cfg

    @staticmethod
    async def _refuse(send: Any, exc: ModelApiError, path: str = "") -> None:
        body = json.dumps(_error_body_for(path, exc.status, exc.detail, exc.kind, exc.code)).encode("utf-8")
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode("ascii"))]
        if exc.http_status == 401:
            headers.append((b"www-authenticate", b"Bearer"))
        await send({"type": "http.response.start", "status": exc.http_status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    def _refusal(self, scope: dict) -> ModelApiError | None:
        host = _header(scope, b"host")
        if not _peer_is_loopback_address(scope) or not host or not _is_loopback_hostname(_hostname(host)):
            return ModelApiError(
                403, "ERROR_MODEL_API_HOST_NOT_ALLOWED", "The model API only answers on this computer's local address.", kind="permission_error"
            )
        origin = _header(scope, b"origin")
        cross_site = _header(scope, b"sec-fetch-site").lower() == "cross-site"
        if origin or cross_site:
            # A web page is calling. Only a page served from this same address may; no other site is ever allowed.
            from urllib.parse import urlsplit

            if cross_site or urlsplit(origin).netloc.lower() != host.lower():
                return ModelApiError(
                    403, "ERROR_MODEL_API_CROSS_SITE", "The model API does not accept requests from web pages on other sites.", kind="permission_error"
                )
        return None

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # type: ignore[operator]
            return
        refusal = self._refusal(scope)
        if refusal is None and not (scope.get("path") in PUBLIC_PATHS and str(scope.get("method", "")).upper() == "GET"):
            authorization = _header(scope, b"authorization")
            scheme, _, presented = authorization.partition(" ")
            route = (str(scope.get("method", "")).upper(), str(scope.get("path", "")))
            needed = model_api_keys.SCOPE_MANAGE if route in MANAGE_ROUTES else model_api_keys.SCOPE_INFERENCE
            record = None
            if scheme.lower() == "bearer" and presented.strip():
                record = await asyncio.to_thread(model_api_keys.verify_key, presented.strip(), self.cfg)
            if record is None:
                refusal = ModelApiError(
                    401,
                    "ERROR_MODEL_API_KEY_INVALID",
                    "A model API key is required: send 'Authorization: Bearer <key>'. Create one with 'mucaro model-api keys create'.",
                    kind="authentication_error",
                    code="invalid_api_key",
                )
            elif needed not in record["scopes"]:
                refusal = ModelApiError(403, "ERROR_MODEL_API_KEY_SCOPE", f"This key does not have the '{needed}' scope.", kind="permission_error")
            else:
                scope.setdefault("state", {})["model_api_key_id"] = record["id"]
        if refusal is not None:
            await self._refuse(send, refusal, str(scope.get("path", "")))
            return
        await self.app(scope, receive, send)  # type: ignore[operator]


# -- forwarding to the engine -----------------------------------------------------------------------------


class _Upstream:
    """An open, streamed reply from the engine, holding the model's lease until ``close``."""

    def __init__(
        self, lease: Any, instance: Any, connection: http.client.HTTPConnection, sock: socket.socket | None, response: http.client.HTTPResponse
    ) -> None:
        self._lease = lease
        self._instance = instance
        self._tail = b""
        self._connection = connection
        self._sock = sock
        self._response = response
        self._lock = threading.Lock()
        self._closed = False
        self.aborted = False
        self.failed = False
        self.status = response.status
        self.content_type = response.getheader("Content-Type") or "text/event-stream"

    def read_chunk(self) -> bytes:
        try:
            chunk = self._response.read1(STREAM_READ_BYTES)
        except (OSError, http.client.HTTPException, ValueError):
            self.failed = not self.aborted
            return b""
        if chunk:
            self._tail = (self._tail + chunk)[-64:]
        elif not self.aborted and b"[DONE]" not in self._tail:
            # The stream ended without its end marker. That is a failure only if the engine process is gone.
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._instance.process.wait(1.0)
            self.failed = not self._instance.alive()
        return chunk

    def abort(self) -> None:
        """Unblock a reader that is waiting for the engine, because the caller has gone away."""
        self.aborted = True
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        with contextlib.suppress(OSError, http.client.HTTPException):
            self._response.close()
        with contextlib.suppress(OSError):
            self._connection.close()
        self._lease.__exit__(None, None, None)


def _engine_refusal(exc: EngineError) -> ModelApiError:
    return ModelApiError(503, exc.status, exc.detail, kind="server_error")


def _require_model_permission(cfg: Settings) -> None:
    """The model permission gate. It comes before any engine is started or leased."""
    try:
        require_permission(
            PermissionRequest(capability="model.invoke", subject="model_api.forward", target="builtin_engine", origin="agent"),
            cfg=cfg,
        )
    except PermissionEngineError as exc:
        raise ModelApiError(403, exc.status, exc.detail, kind="permission_error") from exc


def _open_upstream(ref: str, path: str, body: bytes, cfg: Settings) -> tuple[int, str, bytes] | _Upstream:
    """Send one request to the model's engine.

    A reply that is not an event stream is read in full and returned as ``(status, content type, body)``. An event
    stream is returned open. If the engine process has died, it is started again once and the request repeated;
    that can only happen here, before any byte has gone to the caller.
    """
    _require_model_permission(cfg)
    timeout = upstream_timeout_seconds()
    for attempt in (1, 2):
        lease = model_scheduler.lease(ref, cfg)
        try:
            instance = lease.__enter__()
        except EngineError as exc:
            raise _engine_refusal(exc) from exc
        connection = http.client.HTTPConnection(ENGINE_HOST, instance.port, timeout=timeout)
        handed_over = False
        try:
            try:
                connection.request(
                    "POST",
                    "/v1" + path,
                    body=body,
                    headers={"Authorization": f"Bearer {instance.api_key}", "Content-Type": "application/json", "Accept": "*/*"},
                )
                sock = connection.sock
                response = connection.getresponse()
                content_type = response.getheader("Content-Type") or "application/json"
                if response.status == 401:
                    raise ModelApiError(502, "ERROR_ENGINE_MODEL_UNAVAILABLE", "The model engine refused Mucaro's own request.", kind="server_error")
                if content_type.lower().startswith("text/event-stream"):
                    handed_over = True
                    return _Upstream(lease, instance, connection, sock, response)
                reply = response.read(MAX_BUFFERED_REPLY_BYTES + 1)
                if len(reply) > MAX_BUFFERED_REPLY_BYTES:
                    raise ModelApiError(502, "ERROR_MODEL_API_REPLY_TOO_LARGE", "The model engine's reply was too large to relay.", kind="server_error")
                return response.status, content_type, reply
            except (OSError, http.client.HTTPException) as exc:
                # The connection can drop a moment before the process is seen to have exited.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    instance.process.wait(1.0)
                if instance.alive():
                    timed_out = isinstance(exc, TimeoutError)
                    raise ModelApiError(
                        504 if timed_out else 502,
                        "ERROR_ENGINE_TIMEOUT" if timed_out else "ERROR_ENGINE_MODEL_UNAVAILABLE",
                        f"The model engine did not answer for {ref}: {exc.__class__.__name__}.",
                        kind="server_error",
                    ) from exc
                tail = " | ".join(instance.log_tail(3))
        finally:
            if not handed_over:
                with contextlib.suppress(OSError):
                    connection.close()
                lease.__exit__(None, None, None)
        if attempt == 2:
            raise ModelApiError(
                502, "ERROR_ENGINE_CRASHED", f"The model engine stopped while answering with {ref}." + (f" Last output: {tail}" if tail else ""), kind="server_error"
            )
        try:
            model_scheduler.SCHEDULER.restart(ref, cfg)
        except EngineError as exc:
            raise _engine_refusal(exc) from exc
    raise ModelApiError(502, "ERROR_ENGINE_CRASHED", f"The model engine stopped while answering with {ref}.", kind="server_error")


class _StreamRelay(Response):
    """Relays an event stream from the engine and gives the model back as soon as either side stops."""

    def __init__(self, upstream: _Upstream, translator: Any = None) -> None:
        """``translator`` (``content_type``, ``feed``, ``finish``, ``failure``) rewrites the stream into another format."""
        super().__init__(content=None, status_code=upstream.status)
        self.upstream = upstream
        self.translator = translator

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        upstream = self.upstream
        translator = self.translator
        content_type = translator.content_type if translator is not None else upstream.content_type

        async def watch_caller() -> None:
            while True:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    upstream.abort()
                    return

        watcher = asyncio.ensure_future(watch_caller())
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": upstream.status,
                    "headers": [
                        (b"content-type", content_type.encode("latin-1")),
                        (b"cache-control", b"no-cache"),
                        (b"x-accel-buffering", b"no"),
                    ],
                }
            )
            while True:
                chunk = await asyncio.to_thread(upstream.read_chunk)
                if not chunk:
                    break
                if translator is not None:
                    chunk = translator.feed(chunk)
                if chunk:
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
            if upstream.failed:
                # The engine went away in the middle of the answer. The caller is told; nothing is retried.
                detail = "The model engine stopped before the answer was complete."
                if translator is not None:
                    ending = translator.failure("ERROR_ENGINE_CRASHED", detail)
                else:
                    ending = f"data: {json.dumps(_error_body('ERROR_ENGINE_CRASHED', detail, 'server_error'))}\n\n".encode()
                await send({"type": "http.response.body", "body": ending, "more_body": True})
            elif translator is not None and not upstream.aborted:
                ending = translator.finish()
                if ending:
                    await send({"type": "http.response.body", "body": ending, "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            watcher.cancel()
            upstream.abort()
            await asyncio.shield(asyncio.to_thread(upstream.close))


async def _read_body(request: Request) -> bytes:
    limit = max_body_bytes()
    too_large = ModelApiError(413, "ERROR_MODEL_API_BODY_TOO_LARGE", f"The request body is larger than {limit} bytes.")
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise too_large
        except ValueError as exc:
            raise ModelApiError(400, "ERROR_MODEL_API_BODY_INVALID", "Content-Length is not a number.") from exc
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > limit:
            raise too_large
    return bytes(received)


def _resolve(payload: dict[str, Any], need: str, cfg: Settings) -> str:
    """The store's spelling of the model a request names, after checking it can do what the endpoint needs."""
    name = payload.get("model")
    if not isinstance(name, str) or not name.strip():
        raise ModelApiError(400, "ERROR_MODEL_API_MODEL_REQUIRED", "The request must name a model in 'model'.")
    try:
        manifest = model_store.load_manifest(name.strip(), cfg)
    except ModelStoreError as exc:
        raise ModelApiError(
            404, "ERROR_MODEL_API_MODEL_NOT_FOUND", f"The model '{name}' is not in Mucaro's model store.", kind="not_found_error", code="model_not_found"
        ) from exc
    capabilities = list(manifest.get("capabilities") or [])
    embedding_only = capabilities == ["embedding.generate"]
    if need == "embedding.generate" and not embedding_only:
        raise ModelApiError(400, "ERROR_MODEL_API_NOT_AN_EMBEDDING_MODEL", f"'{manifest['ref']}' is not an embedding model, so it cannot produce embeddings.")
    if need == "text.generate" and (embedding_only or "text.generate" not in capabilities):
        raise ModelApiError(400, "ERROR_MODEL_API_NOT_A_TEXT_MODEL", f"'{manifest['ref']}' cannot generate text.")
    return str(manifest["ref"])


def _created_seconds(value: Any) -> int:
    try:
        return int(datetime.fromisoformat(str(value)).timestamp())
    except ValueError:
        return 0


def _model_cards(cfg: Settings) -> list[dict[str, Any]]:
    try:
        listing = model_store.list_models(cfg)
    except (ModelStoreError, OSError):
        return []
    return [
        {"id": row["ref"], "object": "model", "created": _created_seconds(row.get("created_at")), "owned_by": "mucaro"}
        for row in listing["models"]
        if row.get("complete") and ({"text.generate", "embedding.generate"} & set(row.get("capabilities") or []))
    ]


def create_model_api(cfg: Settings = settings) -> FastAPI:
    app = FastAPI(title="Mucaro AI model API", version="1", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(ModelApiGateMiddleware, cfg=cfg)
    app.add_middleware(SecurityHeadersMiddleware)

    @app.exception_handler(ModelApiError)
    async def refused(request: Request, exc: ModelApiError) -> JSONResponse:
        return _error_response(exc, request.url.path)

    @app.exception_handler(StarletteHTTPException)
    async def http_refused(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        kind = "not_found_error" if exc.status_code == 404 else "invalid_request_error"
        body = _error_body_for(request.url.path, f"ERROR_MODEL_API_HTTP_{exc.status_code}", str(exc.detail), kind)
        return JSONResponse(body, status_code=exc.status_code)

    async def forward(request: Request, path: str, need: str) -> Response:
        raw = await _read_body(request)
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ModelApiError(400, "ERROR_MODEL_API_BODY_INVALID", "The request body is not valid JSON.") from exc
        if not isinstance(payload, dict):
            raise ModelApiError(400, "ERROR_MODEL_API_BODY_INVALID", "The request body must be a JSON object.")
        ref = await asyncio.to_thread(_resolve, payload, need, cfg)
        # The engine knows the model by the store's spelling of its name; nothing else in the request is changed.
        payload["model"] = ref
        opened = await asyncio.to_thread(_open_upstream, ref, path, json.dumps(payload).encode("utf-8"), cfg)
        if isinstance(opened, _Upstream):
            return _StreamRelay(opened)
        status, content_type, reply = opened
        return Response(content=reply, status_code=status, media_type=content_type)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "MODEL_API_OK"}

    @app.get("/v1/models")
    def models() -> dict[str, Any]:
        return {"object": "list", "data": _model_cards(cfg)}

    @app.get("/v1/models/{model:path}")
    def model(model: str) -> dict[str, Any]:
        try:
            wanted = model_store.normalize_ref(model)
        except ModelStoreError:
            wanted = model
        for card in _model_cards(cfg):
            if card["id"] == wanted:
                return card
        raise ModelApiError(
            404, "ERROR_MODEL_API_MODEL_NOT_FOUND", f"The model '{model}' is not in Mucaro's model store.", kind="not_found_error", code="model_not_found"
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> Response:
        return await forward(request, "/chat/completions", "text.generate")

    @app.post("/v1/completions")
    async def completions(request: Request) -> Response:
        return await forward(request, "/completions", "text.generate")

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> Response:
        return await forward(request, "/embeddings", "embedding.generate")

    model_api_ollama.register(app, cfg)
    return app


# -- the listener -----------------------------------------------------------------------------------------


class ModelApiListenerError(RuntimeError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


class ModelApiListener:
    """The model API served by its own uvicorn server on a loopback socket, in a background thread."""

    def __init__(self, cfg: Settings, port: int) -> None:
        import uvicorn

        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.socket.bind((LISTEN_HOST, port))
        except OSError as exc:
            self.socket.close()
            raise ModelApiListenerError(
                "ERROR_MODEL_API_PORT_UNAVAILABLE", f"The model API could not listen on {LISTEN_HOST}:{port}: {exc.strerror or exc}."
            ) from exc
        self.port = int(self.socket.getsockname()[1])
        config = uvicorn.Config(
            create_model_api(cfg), log_level="warning", access_log=False, lifespan="off", server_header=False, timeout_graceful_shutdown=3
        )
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.socket]}, name="mucaro-model-api", daemon=True)

    @property
    def url(self) -> str:
        return f"http://{LISTEN_HOST}:{self.port}/v1"

    def start(self, timeout: float = 10.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.server.started:
                return
            if not self.thread.is_alive():
                break
            time.sleep(0.02)
        self.stop()
        raise ModelApiListenerError("ERROR_MODEL_API_START_FAILED", "The model API listener did not start.")

    def stop(self, timeout: float = 6.0) -> None:
        self.server.should_exit = True
        if self.thread.is_alive():
            self.thread.join(timeout)
        with contextlib.suppress(OSError):
            self.socket.close()


def start_listener(cfg: Settings = settings, *, port: int | None = None, host: str = LISTEN_HOST) -> ModelApiListener:
    """Start the model API. Refused off loopback and in the Mac App Store build, where no engine may run."""
    if not _is_loopback_hostname(host):
        raise ModelApiListenerError("ERROR_MODEL_API_BIND_NOT_LOOPBACK", "The model API listens on this computer's local address only.")
    if cfg.distribution_channel == MAC_APP_STORE_DISTRIBUTION_CHANNEL:
        raise ModelApiListenerError("ERROR_MODEL_API_NOT_PERMITTED", "The model API is not available in the Mac App Store build.")
    listener = ModelApiListener(cfg, configured_port() if port is None else port)
    listener.start()
    return listener


def listener_answers(port: int | None = None) -> bool:
    """Whether a Mucaro model API answers ``/health`` on the port. Never goes through a proxy."""
    connection = http.client.HTTPConnection(LISTEN_HOST, configured_port() if port is None else port, timeout=1.5)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read() or b"{}").get("status") == "MODEL_API_OK"
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


class ModelApiControl:
    """The one model API listener of this process, so the running service can start and stop it.

    Stopping the listener leaves loaded models alone; they belong to the scheduler.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listener: ModelApiListener | None = None
        self._data_dir: Any = None
        self._last_error: tuple[str, str] | None = None

    def start(self, cfg: Settings = settings, *, port: int | None = None) -> ModelApiListener:
        """Start the listener, or return the running one if it is already on the wanted port."""
        with self._lock:
            wanted = configured_port() if port is None else port
            current = self._listener
            same_place = self._data_dir == cfg.processed_dir
            if current is not None and current.thread.is_alive() and same_place and wanted in (0, current.port):
                return current
            if current is not None:
                current.stop()
                self._listener = None
            try:
                self._listener = start_listener(cfg, port=wanted)
            except ModelApiListenerError as exc:
                self._last_error = (exc.status, exc.detail)
                raise
            self._last_error = None
            self._data_dir = cfg.processed_dir
            return self._listener

    def stop(self) -> bool:
        with self._lock:
            current, self._listener = self._listener, None
            self._last_error = None
        if current is None:
            return False
        current.stop()
        return True

    def status(self) -> dict[str, Any]:
        with self._lock:
            current = self._listener
            listening = current is not None and current.thread.is_alive()
            error = self._last_error
        return {
            "listening": listening,
            "host": LISTEN_HOST,
            "port": current.port if listening and current is not None else None,
            "error": {"status": error[0], "detail": error[1]} if error and not listening else None,
        }


CONTROL = ModelApiControl()

# Imported last: the Ollama-format endpoints are built from the pieces above.
from . import model_api_ollama
