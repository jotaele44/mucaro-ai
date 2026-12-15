from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from pathlib import PurePath

from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .auth import (
    browser_request_refusal,
    is_public_api_path,
    require_operator_auth,
    require_remote_token,
)
from .config import Settings, settings
from .db import get_connection, init_db
from .error_categories import classify_error
from .execution_entry import (
    ExecutionEntryError,
    resume_pending_entry_decisions,
)

from .ingestion import (
    FOLDER_SUPPORTED_SUFFIXES,
    ingest_file,  # noqa: F401 (routes call it as main.<name>; tests patch it here)
)
from .model_engine import reap_registered
from .schedules import (
    start_scheduler,
)
from .security import SecurityProfileError, enforce_startup_security
from .services import answer_question  # noqa: F401 (routes call it as main.<name>; tests patch it here)
from .tools import (
    reconcile_interrupted_tool_calls,
)
from .transcription import MAX_AUDIO_BYTES  # noqa: F401 (routes call it as main.<name>; tests patch it here)
from .work_runs import (
    RunError,
    reconcile_runs_on_startup,
    resume_waiting_run,
    run_for_interaction,
)

SUPPORTED_UPLOAD_SUFFIXES = FOLDER_SUPPORTED_SUFFIXES
GENERATED_NAME_PATTERN = re.compile(r"^(src_|run_|chunk_)", re.IGNORECASE)
logger = logging.getLogger(__name__)
# Recovery failures that mean "the running source no longer matches the source the
# decision was claimed under". These are expected after a code update and clear by
# themselves once the source matches again; anything else is an integrity problem.
EXECUTION_ENTRY_SOURCE_RECOVERY_STATUSES = frozenset(
    {
        "ERROR_EXECUTION_ENTRY_SOURCE_DRIFT",
        "ERROR_EXECUTION_ENTRY_SOURCE_IDENTITY_UNAVAILABLE",
    }
)


def api_error(status: str, detail: str, *, status_code: int = 400, **extra: object) -> HTTPException:
    payload = {"status": status, "category": classify_error(status), "detail": detail}
    payload.update(extra)
    return HTTPException(status_code=status_code, detail=payload)


def sanitize_upload_filename(filename: str | None) -> str:
    raw = (filename or "").strip()
    if not raw:
        raise api_error("ERROR_EMPTY_FILENAME", "Upload filename is required.")
    parts = [part for part in re.split(r"[\\/]+", raw) if part]
    if any(part in {".", ".."} for part in parts):
        raise api_error("ERROR_UNSAFE_FILENAME", "Upload filename must not contain traversal segments.")
    name = PurePath(parts[-1] if parts else raw).name
    if not name or name.startswith(".") or GENERATED_NAME_PATTERN.match(name):
        raise api_error("ERROR_UNSAFE_FILENAME", "Upload filename is hidden, generated, or empty.", filename=name)
    suffix = PurePath(name).suffix.lower()
    if suffix not in SUPPORTED_UPLOAD_SUFFIXES:
        raise api_error(
            "ERROR_UNSUPPORTED_FILE_TYPE",
            f"Supported file types: {', '.join(sorted(SUPPORTED_UPLOAD_SUFFIXES))}.",
            filename=name,
        )
    return name


async def read_limited_upload(upload: UploadFile, max_bytes: int) -> bytes:
    content = await upload.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise api_error(
            "ERROR_UPLOAD_TOO_LARGE",
            f"Upload exceeds {max_bytes} bytes.",
            max_upload_bytes=max_bytes,
        )
    return content


SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (
        b"content-security-policy",
        b"default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
        b"connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    ),
)


class SecurityHeadersMiddleware:
    """Pure ASGI middleware (safe for streamed responses) adding browser hardening headers."""

    def __init__(self, app: object) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)  # type: ignore[operator]
            return

        async def send_with_headers(message: dict) -> None:
            if message.get("type") == "http.response.start":
                present = {key.lower() for key, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (key, value) for key, value in SECURITY_HEADERS if key not in present
                ]
            await send(message)  # type: ignore[operator]

        await self.app(scope, receive, send_with_headers)  # type: ignore[operator]


class BrowserRequestGuardMiddleware:
    """Pure ASGI middleware refusing rebinding and cross-site state-changing requests (see auth)."""

    def __init__(self, app: object, cfg: Settings) -> None:
        self.app = app
        self.cfg = cfg

    async def __call__(self, scope: dict, receive: object, send: object) -> None:
        refusal = browser_request_refusal(self.cfg, scope) if scope.get("type") == "http" else None
        if refusal is None:
            await self.app(scope, receive, send)  # type: ignore[operator]
            return
        status, detail = refusal
        body = json.dumps(
            {"detail": {"status": status, "category": classify_error(status), "detail": detail}}
        ).encode("utf-8")
        await send(  # type: ignore[operator]
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})  # type: ignore[operator]


def _claimed_entry_decision_ids(cfg: Settings) -> list[str]:
    """Read-only list of decisions still CLAIMED, used only to give recovery logs context."""
    conn = get_connection(cfg.sqlite_path)
    try:
        rows = conn.execute(
            "SELECT decision_id FROM execution_entry_decisions WHERE state = 'CLAIMED' ORDER BY rowid ASC"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return [str(row["decision_id"]) for row in rows]


def _resume_pending_entry_decisions_at_startup(cfg: Settings) -> None:
    """Resume decisions stranded in CLAIMED without letting a recovery failure block boot.

    A decision is stranded when the process died between claim and dispatch. If the
    runtime source commit changed since (any code update), dispatch correctly refuses
    with ERROR_EXECUTION_ENTRY_SOURCE_DRIFT. That refusal must not stop the server from
    starting: the decision stays CLAIMED, nothing is dispatched for it, and it is
    resumed on a later start whose source identity matches the claimed artifact.
    resume_pending_entry_decisions stops at the first failing decision, so decisions
    ordered behind it are retried on the next start as well.
    """
    try:
        resume_pending_entry_decisions(cfg)
    except ExecutionEntryError as exc:
        log = logger.warning if exc.status in EXECUTION_ENTRY_SOURCE_RECOVERY_STATUSES else logger.error
        log(
            "execution-entry startup recovery deferred: status=%s detail=%s still_claimed_decisions=%s; "
            "these decisions were left in state CLAIMED and are retried on the next start",
            exc.status,
            exc.detail,
            _claimed_entry_decision_ids(cfg),
        )


def create_app(cfg: Settings = settings) -> FastAPI:
    try:
        enforce_startup_security(cfg)
    except SecurityProfileError as exc:
        raise RuntimeError(f"{exc.status}: {exc.detail}") from exc
    def require_auth_unless_public(
        request: Request,
        authorization: str | None = Header(default=None),
        x_mucaro_token: str | None = Header(default=None),
    ) -> dict:
        if is_public_api_path(request.url.path):
            return {"status": "AUTH_PUBLIC_ROUTE"}
        require_remote_token(cfg, request.scope)
        return require_operator_auth(cfg, authorization=authorization, x_mucaro_token=x_mucaro_token)

    # Engines left running by a Mucaro that was killed are stopped here; with no registry file this does nothing.
    with contextlib.suppress(OSError, ValueError):
        reap_registered(cfg)
    app = FastAPI(title="Mucaro AI", version="0.1.24", dependencies=[Depends(require_auth_unless_public)])
    app.add_middleware(BrowserRequestGuardMiddleware, cfg=cfg)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.cors_origins),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    cfg.ensure_dirs()
    init_db(cfg.sqlite_path)
    reconcile_interrupted_tool_calls(cfg)
    reconcile_runs_on_startup(cfg)
    _resume_pending_entry_decisions_at_startup(cfg)
    if cfg.scheduler_enabled:
        start_scheduler(cfg)

    def resume_for_tool_call(result: dict) -> dict:
        run_id = (result.get("tool_call") or {}).get("run_id")
        if run_id:
            resume_waiting_run(run_id, cfg)
        return result

    def resume_for_interaction(interaction_id: str) -> None:
        run_id = run_for_interaction(interaction_id, cfg)
        if run_id:
            resume_waiting_run(run_id, cfg)

    def run_error(exc: RunError) -> HTTPException:
        not_found = exc.status in {"ERROR_RUN_NOT_FOUND", "ERROR_CONVERSATION_NOT_FOUND"}
        conflict = exc.status in {"ERROR_RUN_VERSION_CONFLICT", "ERROR_RUN_NOT_QUEUED", "ERROR_RUN_ALREADY_FINISHED"}
        return api_error(exc.status, exc.detail, status_code=404 if not_found else 409 if conflict else 400)

    def execution_entry_actor(auth: dict) -> str:
        return "operator" if auth.get("status") == "AUTH_OK" else "local_operator"

    def execution_entry_error(exc: ExecutionEntryError) -> HTTPException:
        not_found = exc.status in {"ERROR_EXECUTION_ENTRY_NOT_FOUND", "ERROR_EXECUTION_ENTRY_DECISION_NOT_FOUND"}
        conflict = exc.status in {
            "ERROR_EXECUTION_ENTRY_VERSION_CONFLICT",
            "ERROR_EXECUTION_ENTRY_STALE_REVISION",
            "ERROR_EXECUTION_ENTRY_IDEMPOTENCY_CONFLICT",
            "ERROR_EXECUTION_ENTRY_CONFLICTING_RUN",
            "ERROR_EXECUTION_ENTRY_SOURCE_DRIFT",
        }
        return api_error(exc.status, exc.detail, status_code=404 if not_found else 409 if conflict else 400)

    def require_auth(
        authorization: str | None = Header(default=None),
        x_mucaro_token: str | None = Header(default=None),
    ) -> dict:
        return require_operator_auth(cfg, authorization=authorization, x_mucaro_token=x_mucaro_token)

    # Routes live in backend/app/routes/, one module per area, registered in their original order.
    from importlib import import_module

    from .routes import AREAS
    from .routes._context import RouteContext

    ctx = RouteContext(
        cfg=cfg,
        execution_entry_actor=execution_entry_actor,
        execution_entry_error=execution_entry_error,
        require_auth=require_auth,
        require_auth_unless_public=require_auth_unless_public,
        resume_for_interaction=resume_for_interaction,
        resume_for_tool_call=resume_for_tool_call,
        run_error=run_error,
    )
    for area in AREAS:
        import_module(f".routes.{area}", __package__).register(app, ctx)

    frontend_dist = cfg.project_root / "frontend" / "dist"
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")
    return app


app = create_app(settings)
