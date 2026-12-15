from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
from pathlib import Path, PurePath

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .attachments import MAX_PDF_BYTES, AttachmentError, attachment_file, list_attachments, save_attachment
from .auth import (
    auth_status,
    browser_request_refusal,
    client_is_remote,
    is_public_api_path,
    require_operator_auth,
    require_remote_token,
)
from .config import Settings, settings
from .error_categories import classify_error
from .conversations import (
    ConversationMessageEditError,
    append_answer_turn,
    build_conversation_context,
    create_conversation,
    delete_conversation,
    edit_conversation_message,
    get_conversation,
    list_conversations,
    list_conversations_page,
    rename_conversation,
    set_conversation_model,
    set_conversation_repo,
)
from .coding_container import _validate_coding_image as validate_coding_image
from .coding_remote import github_remote_of
from .coding_workspace import CodingWorkspaceError, resolve_repository
from .container_runtime import ContainerRuntimeError
from .db import get_connection, get_payload, init_db, list_payloads, list_payloads_page, upsert_payload
from .development_workbench import WorkbenchPlanError, compile_plan as compile_workbench_plan
from .execution_entry import (
    ExecutionEntryError,
    create_entry_artifact,
    current_conversation_entry_context,
    decide_entry,
    get_entry_artifact,
    entry_labels,
    get_entry_decision,
    resume_interrupted_entry_decision,
    resume_pending_entry_decisions,
    transition_entry_artifact,
)
from .execution_gate import analyze_task, approve_execution
from .execution_workbench import create_plan as create_workbench_execution_plan
from .exports import EXPORT_FILES, export_file_path
from .ingestion import (
    FOLDER_SUPPORTED_SUFFIXES,
    IngestLimitError,
    delete_source,
    get_chunks,
    get_index_status,
    get_sources,
    ingest_file,
    ingest_folder,
    reindex_sources,
)
from .parser import ParseError
from .models import (
    ConnectorRequest,
    ScheduleRequest,
    ScheduleUpdate,
    ApprovalRequest,
    AskRequest,
    ConversationCreateRequest,
    ConversationModelConfig,
    ConversationRepoRequest,
    ConversationUpdateRequest,
    EngineLoadRequest,
    EngineUnloadRequest,
    ModelCopyRequest,
    ModelImportRequest,
    ModelProbeRequest,
    ModelSettingsRequest,
    DirectoryPermissionRequest,
    ExecutionEntryCreateRequest,
    ExecutionEntryDecisionRequest,
    ExecutionEntryResumeRequest,
    ExecutionEntryStateRequest,
    IngestPathRequest,
    InteractionCreateRequest,
    InteractionDismissRequest,
    InteractionResolveRequest,
    MemoryCreateRequest,
    MemoryUpdateRequest,
    MessageEditRequest,
    MessageRequest,
    RunEditRequest,
    PlanRequest,
    WorkbenchPlanRequest,
    ToolCallRequest,
    ToolDecisionRequest,
    WorkspaceProfileRequest,
)
from .model_router import ModelProviderError, list_model_providers, model_provider_names, probe_model_server
from .github_pull_requests import REPO_PATTERN as GITHUB_REPO_PATTERN
from .governance_audit import list_governance_events
from .permission_leases import verify_permission_lease_audit_chain
from .model_settings import ModelSettingsError, public_model_settings, save_model_settings
from .model_engine import EngineError, engine_status, reap_registered
from .model_scheduler import SCHEDULER as ENGINE_SCHEDULER
from .model_store import ModelStoreError, copy_model, import_model, list_models, remove_model, show_model
from .mcp_servers import ConnectorError, delete_connector, list_connectors, refresh_tools, save_connector
from .schedules import ScheduleError, create_schedule, delete_schedule, list_schedules, run_now, start_scheduler, update_schedule
from .transcription import MAX_AUDIO_BYTES, TranscriptionError, speech_status, transcribe
from .multimodal import MULTIMODAL_SUFFIXES
from .offline import build_offline_manifest
from .memory import (
    MemoryError,
    delete_memory_item,
    export_memory,
    list_memory_items,
    remember_memory_item,
    set_memory_enabled,
)
from .permissions import (
    DirectoryPermissionError,
    check_directory_permission,
    grant_directory,
    load_directory_grants,
    revoke_directory,
)
from .runtime_identity import current_git_head
from .response_flow import (
    InteractionError,
    create_interaction,
    dismiss_interaction,
    envelope_for_conversation,
    get_pending_interaction,
    list_interactions,
    resolve_interaction,
)
from .security import SecurityProfileError, build_security_report, enforce_startup_security
from .services import answer_question
from .tools import (
    ToolRuntimeError,
    approve_tool_call,
    cancel_tool_call,
    reconcile_interrupted_tool_calls,
    summarize_tool_calls,
    verify_tool_audit_chain,
    deny_tool_call,
    list_tool_audit_events,
    list_tool_calls,
    list_tools,
    request_tool_call,
    run_tool_call,
)
from .validation import validate_project_json
from .work_runs import (
    RunError,
    available_modes,
    conversation_activity,
    edit_queued_run,
    get_run,
    idle_activity,
    list_run_events,
    list_runs,
    reconcile_runs_on_startup,
    resume_waiting_run,
    run_envelope,
    run_for_interaction,
    stop_run,
    astream_run_events,
    submit_message,
)
from .workspaces import list_workspace_profiles, upsert_workspace_profile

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

    # These two routes are public so a client can discover that a token is needed. A remote peer learns that and
    # nothing about the host: no filesystem paths and no origin list.
    @app.get("/health")
    def health(request: Request) -> dict:
        payload = {"status": "OK", "model_provider": cfg.default_model_provider}
        if not client_is_remote(request.scope):
            payload["project_root"] = str(cfg.project_root)
        return payload

    @app.get("/config")
    def config_status(request: Request) -> dict:
        payload = {
            "status": "CONFIG_OK",
            "project_root": str(cfg.project_root),
            "data_dir": str(cfg.data_dir),
            "workspace_profile": cfg.workspace_profile,
            "model_provider": cfg.default_model_provider,
            "model_name": cfg.default_model_name,
            "max_upload_bytes": cfg.max_upload_bytes,
            "cors_origins": list(cfg.cors_origins),
            "auth": auth_status(cfg),
            "security": build_security_report(cfg),
        }
        if client_is_remote(request.scope):
            for key in ("project_root", "data_dir", "cors_origins"):
                payload.pop(key)
        return payload

    @app.get("/security")
    def security_status() -> dict:
        return build_security_report(cfg)

    @app.post("/execution-entry/artifacts")
    def create_execution_entry(req: ExecutionEntryCreateRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return create_entry_artifact(
                mode=req.mode,
                objective_id=req.objective_id,
                conversation_id=req.conversation_id,
                prompt=req.prompt,
                runtime_mode=req.runtime_mode,
                options=req.options,
                source_commit=req.source_commit,
                required_gates=[row.model_dump() for row in req.required_gates],
                actor=execution_entry_actor(_auth),
                authorized_actors=[execution_entry_actor(_auth)],
                policy_version=req.policy_version,
                cfg=cfg,
            )
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.get("/execution-entry/artifacts/{artifact_id}")
    def execution_entry_artifact(artifact_id: str, revision: int | None = None) -> dict:
        try:
            return get_entry_artifact(artifact_id, revision, cfg)
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.get("/conversations/{conversation_id}/execution-entry")
    def conversation_execution_entry(conversation_id: str) -> dict:
        if get_conversation(conversation_id, cfg) is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        try:
            return current_conversation_entry_context(conversation_id, cfg)
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.post("/execution-entry/artifacts/{artifact_id}/{revision}/state")
    def approve_execution_entry(
        artifact_id: str,
        revision: int,
        req: ExecutionEntryStateRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return transition_entry_artifact(
                artifact_id,
                revision,
                expected_version=req.expected_version,
                target_state=req.target_state,
                actor=execution_entry_actor(_auth),
                cfg=cfg,
            )
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.post("/execution-entry/artifacts/{artifact_id}/{revision}/decisions")
    def execution_entry_decision(
        artifact_id: str,
        revision: int,
        req: ExecutionEntryDecisionRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return decide_entry(
                artifact_id,
                revision,
                action=req.action,
                expected_version=req.expected_version,
                actor=execution_entry_actor(_auth),
                idempotency_key=req.idempotency_key,
                source_commit=req.source_commit,
                changes=req.changes,
                cfg=cfg,
            )
        except (ExecutionEntryError, RunError) as exc:
            if isinstance(exc, ExecutionEntryError):
                raise execution_entry_error(exc) from exc
            raise run_error(exc) from exc

    @app.get("/execution-entry/decisions/{decision_id}")
    def execution_entry_decision_detail(decision_id: str) -> dict:
        try:
            return get_entry_decision(decision_id, cfg)
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.post("/execution-entry/decisions/{decision_id}/resume")
    def resume_execution_entry_decision(
        decision_id: str,
        req: ExecutionEntryResumeRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return resume_interrupted_entry_decision(
                decision_id,
                actor=execution_entry_actor(_auth),
                idempotency_key=req.idempotency_key,
                cfg=cfg,
            )
        except (ExecutionEntryError, RunError) as exc:
            if isinstance(exc, ExecutionEntryError):
                raise execution_entry_error(exc) from exc
            raise run_error(exc) from exc

    @app.get("/execution-entry/labels")
    def execution_entry_labels(locale: str = "en", mode: str = "GOAL") -> dict:
        try:
            return entry_labels(locale, mode)
        except ExecutionEntryError as exc:
            raise execution_entry_error(exc) from exc

    @app.post("/plan")
    def plan(req: PlanRequest, _auth: dict = Depends(require_auth)) -> dict:
        gate = analyze_task(req.user_request, inputs_available=req.inputs_available, approval_state=req.approval_state)
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)
        return gate

    @app.post("/workbench/plan")
    def workbench_plan(req: WorkbenchPlanRequest, _auth: dict = Depends(require_auth)) -> dict:
        """Compile a user-visible workbench plan without granting execution authority."""
        observed_source_head = current_git_head(cfg.project_root)
        claimed_source_head = req.source_commit.lower() if req.source_commit else None
        if claimed_source_head is not None:
            if observed_source_head is None:
                raise api_error(
                    "ERROR_WORKBENCH_SOURCE_IDENTITY_UNAVAILABLE",
                    "A source commit was supplied but the running Mucaro source identity is unavailable.",
                    status_code=422,
                )
            if claimed_source_head != observed_source_head.lower():
                raise api_error(
                    "ERROR_WORKBENCH_SOURCE_IDENTITY_MISMATCH",
                    "The supplied source commit does not match the running Mucaro source identity.",
                    status_code=409,
                    claimed_source_commit=claimed_source_head,
                    observed_source_commit=observed_source_head.lower(),
                )

        try:
            compiled = compile_workbench_plan(
                req.user_request,
                source_commit=claimed_source_head,
                features=req.features,
                approval=False,
            )
            execution_plan = create_workbench_execution_plan(
                req.profile,
                req.network,
                req.hardware,
                req.platforms,
            )
        except (WorkbenchPlanError, ValueError) as exc:
            raise api_error("ERROR_WORKBENCH_PLAN_INVALID", str(exc), status_code=422) from exc

        gate = analyze_task(
            req.user_request,
            inputs_available=req.inputs_available,
            approval_state="NOT_REQUESTED",
        )
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)

        evidence_status = {
            item: {
                "state": (
                    "PASS"
                    if item == "source_commit" and claimed_source_head is not None
                    else "OPEN"
                ),
                "evidence_ref": (
                    observed_source_head.lower()
                    if item == "source_commit" and claimed_source_head is not None and observed_source_head
                    else None
                ),
            }
            for item in compiled["missing_evidence"]
        }
        missing_certification_evidence = [
            item for item, row in evidence_status.items() if row["state"] != "PASS"
        ]
        return {
            "status": "WORKBENCH_PLAN_READY",
            "authority": {
                "planning_compiler": "development_workbench",
                "execution_gate": "execution_gate",
                "run_runtime": "work_runs",
                "plan_only": True,
                "execution_authorized": False,
            },
            "source_identity": {
                "claimed_source_commit": claimed_source_head,
                "observed_source_commit": observed_source_head.lower() if observed_source_head else None,
                "status": "VERIFIED_MATCH" if claimed_source_head is not None else "NOT_CLAIMED",
            },
            "evidence_status": evidence_status,
            "missing_certification_evidence": missing_certification_evidence,
            "gate": gate,
            "workbench_plan": compiled,
            "execution_plan": {
                "profile": execution_plan.profile,
                "network": execution_plan.network,
                "hardware": execution_plan.hardware,
                "platforms": list(execution_plan.platforms),
                "lanes": list(execution_plan.lanes),
                "model_lanes": list(execution_plan.model_lanes),
                "blocked_lanes": list(execution_plan.blocked_lanes),
                "lane_status": [list(row) for row in execution_plan.lane_status],
                "catalog_status": execution_plan.catalog_status,
                "catalog_ref": execution_plan.catalog_ref,
                "state": execution_plan.state,
                "certification": execution_plan.certification,
            },
        }

    @app.post("/approve")
    def approve(req: ApprovalRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            gate = approve_execution(req.gate, req.approved_mode)
        except ValueError as exc:
            raise api_error("ERROR_INVALID_APPROVAL_MODE", str(exc)) from exc
        upsert_payload("execution_gates", "task_id", gate, cfg.sqlite_path)
        return gate

    @app.post("/ingest")
    async def ingest(upload: UploadFile = File(...), _auth: dict = Depends(require_auth)) -> dict:
        safe_name = sanitize_upload_filename(upload.filename)
        target = cfg.input_dir / safe_name
        content = await read_limited_upload(upload, cfg.max_upload_bytes)
        target.write_bytes(content)
        try:
            # Parsing and indexing are blocking work: keep them off the event loop so other requests are served.
            return await run_in_threadpool(ingest_file, target, cfg)
        except (ParseError, IngestLimitError) as exc:
            target.unlink(missing_ok=True)
            raise api_error(exc.status, str(exc), status_code=422, filename=safe_name) from exc
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise api_error("ERROR_INGEST_FAILED", type(exc).__name__, filename=safe_name) from exc

    @app.post("/ingest-path")
    def ingest_path(req: IngestPathRequest, _auth: dict = Depends(require_auth)) -> dict:
        path = Path(req.path).expanduser().resolve()
        if not path.exists():
            raise api_error("ERROR_INPUT_PATH_NOT_FOUND", str(path), status_code=404)
        if not path.is_file() and not path.is_dir():
            raise api_error("ERROR_INPUT_PATH_UNSUPPORTED", str(path))
        permission = check_directory_permission(path, cfg)
        if permission["status"] != "PERMISSION_OK":
            raise api_error(str(permission["status"]), str(permission["detail"]), status_code=403, path=permission["path"])
        try:
            result = ingest_folder(path, cfg) if path.is_dir() else ingest_file(path, cfg)
        except (ParseError, IngestLimitError) as exc:
            raise api_error(exc.status, str(exc), status_code=422, path=str(path)) from exc
        except Exception as exc:
            raise api_error("ERROR_INGEST_FAILED", type(exc).__name__, path=str(path)) from exc
        result["directory_permission"] = permission
        return result

    @app.get("/permissions/directories")
    def directory_permissions() -> dict:
        return {"status": "DIRECTORY_PERMISSIONS_OK", "grants": load_directory_grants(cfg)}

    @app.post("/permissions/directories/check")
    def check_directory(req: DirectoryPermissionRequest) -> dict:
        try:
            return check_directory_permission(req.path, cfg)
        except DirectoryPermissionError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/permissions/directories/grant")
    def grant_directory_permission(req: DirectoryPermissionRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return grant_directory(req.path, cfg, granted_by="api", reason=req.reason)
        except DirectoryPermissionError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/permissions/directories/revoke")
    def revoke_directory_permission(req: DirectoryPermissionRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return revoke_directory(req.path, cfg)
        except DirectoryPermissionError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.get("/sources")
    def sources() -> dict:
        return {"sources": get_sources(cfg), "index": get_index_status(cfg)}

    @app.get("/sources/{source_id}")
    def source_detail(source_id: str) -> dict:
        source = next((row for row in get_sources(cfg) if row.get("source_id") == source_id), None)
        if source is None:
            raise api_error("ERROR_SOURCE_NOT_FOUND", "Source not found.", status_code=404, source_id=source_id)
        chunks = [chunk for chunk in get_chunks(cfg) if chunk.get("source_id") == source_id]
        return {"status": "SOURCE_OK", "source": source, "chunks": chunks}

    @app.post("/sources/reindex")
    def reindex(_auth: dict = Depends(require_auth)) -> dict:
        return reindex_sources(cfg)

    @app.delete("/sources/{source_id}")
    def remove_source(source_id: str, _auth: dict = Depends(require_auth)) -> dict:
        result = delete_source(source_id, cfg)
        if result["status"] == "ERROR_SOURCE_NOT_FOUND":
            raise api_error("ERROR_SOURCE_NOT_FOUND", "Source not found.", status_code=404, source_id=source_id)
        return result

    @app.get("/chunks")
    def chunks() -> dict:
        return {"chunks": get_chunks(cfg)}

    @app.post("/ask")
    def ask(req: AskRequest, _auth: dict = Depends(require_auth)) -> dict:
        return answer_question(
            req.query,
            top_k=req.top_k,
            retrieval_strategy=req.retrieval_strategy,
            model_provider=req.model_provider,
            model_name=req.model_name,
            allow_mock_fallback=req.allow_mock_fallback,
            allow_live=req.allow_live,
            require_offline=req.require_offline,
            cfg=cfg,
        )

    @app.get("/conversations")
    def conversations(limit: int | None = None, cursor: str | None = None) -> dict:
        # Each row carries its thread status so the list can show what is working, waiting or newly finished.
        # Without limit or cursor the full list is returned exactly as before; with them, one page and next_cursor.
        activity = conversation_activity(cfg)
        if limit is None and cursor is None:
            return {
                "conversations": [
                    {**row, "activity": activity.get(row["conversation_id"]) or idle_activity()} for row in list_conversations(cfg)
                ]
            }
        try:
            page = list_conversations_page(cfg, limit=limit or 50, cursor=cursor)
        except ValueError as exc:
            raise api_error("ERROR_INVALID_CURSOR", "Cursor is not valid for this list.") from exc
        return {
            "conversations": [
                {**row, "activity": activity.get(row["conversation_id"]) or idle_activity()} for row in page["conversations"]
            ],
            "next_cursor": page["next_cursor"],
        }

    @app.get("/conversations/activity")
    def conversations_activity() -> dict:
        # The light read the thread list polls while a run is active: run state only, no transcripts.
        # Declared before /conversations/{conversation_id} so "activity" is never taken for an id.
        return {"status": "CONVERSATION_ACTIVITY_OK", "activity": conversation_activity(cfg)}

    @app.post("/conversations")
    def create_chat(req: ConversationCreateRequest, _auth: dict = Depends(require_auth)) -> dict:
        model = req.model.model_dump() if req.model else None
        if model and model["model_provider"].strip().lower() not in model_provider_names():
            raise api_error("ERROR_UNSUPPORTED_MODEL_PROVIDER", model["model_provider"])
        return create_conversation(req.title, cfg, model=model)

    @app.put("/conversations/{conversation_id}/repo")
    def set_chat_repo(conversation_id: str, req: ConversationRepoRequest, _auth: dict = Depends(require_auth)) -> dict:
        """Bind the chat to one repository inside a granted directory; the chat's model can then work on it only."""
        binding: dict | None = None
        if req.repo_root.strip():
            try:
                context = resolve_repository(req.repo_root.strip(), cfg)
            except CodingWorkspaceError as exc:
                denied = "PERMISSION" in exc.status
                raise api_error(exc.status, exc.detail, status_code=403 if denied else 400) from exc
            image = (req.coding_image or "").strip() or None
            if image is not None:
                try:
                    validate_coding_image(image)
                except ContainerRuntimeError as exc:
                    raise api_error(exc.status, exc.detail) from exc
            remote = (req.remote_repo or "").strip() or None
            if remote is not None and not GITHUB_REPO_PATTERN.fullmatch(remote):
                raise api_error("ERROR_CONVERSATION_REPO_REMOTE_INVALID", "GitHub repository must be owner/name.")
            # With no GitHub repository given, use the one the origin remote points at, if any.
            binding = {"repo_root": str(context.repo_root), "coding_image": image,
                       "remote_repo": remote or github_remote_of(context.repo_root, cfg)}
        try:
            return set_conversation_repo(conversation_id, binding, cfg)
        except KeyError as exc:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404) from exc

    @app.put("/conversations/{conversation_id}/model")
    def set_chat_model(conversation_id: str, req: ConversationModelConfig, _auth: dict = Depends(require_auth)) -> dict:
        if req.model_provider.strip().lower() not in model_provider_names():
            raise api_error("ERROR_UNSUPPORTED_MODEL_PROVIDER", req.model_provider)
        try:
            return set_conversation_model(conversation_id, req.model_dump(), cfg)
        except KeyError as exc:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404) from exc

    @app.get("/conversations/{conversation_id}")
    def conversation(conversation_id: str) -> dict:
        payload = get_conversation(conversation_id, cfg)
        if payload is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        return payload

    @app.patch("/conversations/{conversation_id}")
    def rename_chat(
        conversation_id: str,
        req: ConversationUpdateRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return rename_conversation(conversation_id, req.title, cfg)
        except KeyError as exc:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404) from exc
        except ValueError as exc:
            raise api_error(str(exc), "Conversation title is required.") from exc

    @app.delete("/conversations/{conversation_id}")
    def delete_chat(conversation_id: str, _auth: dict = Depends(require_auth)) -> dict:
        result = delete_conversation(conversation_id, cfg)
        if result["status"] == "ERROR_CONVERSATION_NOT_FOUND":
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        return result

    @app.post("/conversations/{conversation_id}/ask")
    def ask_conversation(conversation_id: str, req: AskRequest, _auth: dict = Depends(require_auth)) -> dict:
        existing_conversation = get_conversation(conversation_id, cfg)
        if existing_conversation is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        conversation_context = build_conversation_context(existing_conversation)
        answer = answer_question(
            req.query,
            top_k=req.top_k,
            retrieval_strategy=req.retrieval_strategy,
            model_provider=req.model_provider,
            model_name=req.model_name,
            allow_mock_fallback=req.allow_mock_fallback,
            allow_live=req.allow_live,
            require_offline=req.require_offline,
            conversation_context=conversation_context,
            conversation_scope_id=conversation_id,
            cfg=cfg,
        )
        try:
            conversation_payload = append_answer_turn(conversation_id, req.query, answer, cfg)
        except KeyError as exc:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404) from exc
        return {"answer": answer, "conversation": conversation_payload}

    @app.get("/conversations/{conversation_id}/envelope")
    def conversation_envelope(conversation_id: str) -> dict:
        existing_conversation = get_conversation(conversation_id, cfg)
        if existing_conversation is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        runs = list_runs(conversation_id=conversation_id, limit=100, cfg=cfg)["runs"]
        return {
            "status": "ENVELOPE_OK",
            "envelopes": envelope_for_conversation(existing_conversation, cfg),
            "run_envelopes": [run_envelope(row["run_id"], cfg) for row in reversed(runs)],
        }

    @app.get("/conversations/{conversation_id}/interactions")
    def conversation_interactions(conversation_id: str) -> dict:
        if get_conversation(conversation_id, cfg) is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        return {"status": "INTERACTIONS_OK", "interactions": list_interactions(conversation_id, cfg)}

    @app.get("/conversations/{conversation_id}/interactions/pending")
    def conversation_pending_interaction(conversation_id: str) -> dict:
        if get_conversation(conversation_id, cfg) is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        try:
            pending = get_pending_interaction(conversation_id, cfg)
        except InteractionError as exc:
            raise api_error(exc.status, exc.detail, status_code=409) from exc
        return {
            "status": "INTERACTION_PENDING" if pending is not None else "INTERACTION_NONE_PENDING",
            "interaction": pending,
        }

    @app.post("/conversations/{conversation_id}/interactions")
    def create_conversation_interaction(
        conversation_id: str,
        req: InteractionCreateRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        if get_conversation(conversation_id, cfg) is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        try:
            interaction = create_interaction(
                conversation_id,
                req.question,
                [option.model_dump() for option in req.options],
                allow_freeform=req.allow_freeform,
                dismiss_pending=req.dismiss_pending,
                created_by="api",
                cfg=cfg,
            )
        except InteractionError as exc:
            raise api_error(exc.status, exc.detail, status_code=409) from exc
        return {"status": "INTERACTION_CREATED", "interaction": interaction}

    @app.post("/interactions/{interaction_id}/resolve")
    def resolve_conversation_interaction(
        interaction_id: str,
        req: InteractionResolveRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            interaction = resolve_interaction(
                interaction_id,
                expected_version=req.expected_version,
                resolved_by="api",
                option_id=req.option_id,
                freeform_text=req.freeform_text,
                cfg=cfg,
            )
        except InteractionError as exc:
            status_code = 404 if exc.status == "ERROR_INTERACTION_NOT_FOUND" else 409
            raise api_error(exc.status, exc.detail, status_code=status_code) from exc
        resume_for_interaction(interaction_id)
        return {"status": "INTERACTION_RESOLVED", "interaction": interaction}

    @app.post("/interactions/{interaction_id}/dismiss")
    def dismiss_conversation_interaction(
        interaction_id: str,
        req: InteractionDismissRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            interaction = dismiss_interaction(
                interaction_id,
                expected_version=req.expected_version,
                reason=req.reason,
                dismissed_by="api",
                cfg=cfg,
            )
        except InteractionError as exc:
            status_code = 404 if exc.status == "ERROR_INTERACTION_NOT_FOUND" else 409
            raise api_error(exc.status, exc.detail, status_code=status_code) from exc
        resume_for_interaction(interaction_id)
        return {"status": "INTERACTION_DISMISSED", "interaction": interaction}

    @app.get("/models")
    def models() -> dict:
        return {
            "status": "MODEL_PROVIDERS_OK",
            "providers": list_model_providers(cfg),
            "settings": public_model_settings(cfg),
        }

    @app.put("/models/settings")
    def update_model_settings(req: ModelSettingsRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            saved = save_model_settings(req.model_dump(exclude_none=True), cfg)
        except ModelSettingsError as exc:
            raise api_error(exc.status, exc.detail) from exc
        return {"status": "MODEL_SETTINGS_SAVED", "settings": saved, "providers": list_model_providers(cfg)}

    @app.get("/speech")
    def speech() -> dict:
        return {"status": "SPEECH_STATUS_OK", **speech_status(cfg)}

    @app.post("/transcribe")
    async def transcribe_audio(
        audio: UploadFile = File(...),
        language: str | None = Form(default=None),
        _auth: dict = Depends(require_auth),
    ) -> dict:
        data = await read_limited_upload(audio, MAX_AUDIO_BYTES)
        try:
            # The request to the speech server blocks, so it runs off the event loop.
            result = await run_in_threadpool(transcribe, data, audio.content_type, language=language, cfg=cfg)
        except TranscriptionError as exc:
            raise api_error(exc.status, exc.detail, status_code=exc.http_status) from exc
        return {"status": "TRANSCRIBED", **result}

    @app.post("/models/probe")
    def probe_models(req: ModelProbeRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return probe_model_server(req.base_url, api_key=req.api_key or None, cfg=cfg)
        except ModelSettingsError as exc:
            raise api_error(exc.status, exc.detail) from exc
        except ModelProviderError as exc:
            raise api_error(exc.status, exc.detail, status_code=403) from exc

    def model_store_error(exc: ModelStoreError) -> HTTPException:
        status_code = {
            "ERROR_MODEL_NOT_FOUND": 404,
            "ERROR_MODEL_EXISTS": 409,
            "ERROR_MODEL_IMPORT_NOT_PERMITTED": 403,
            "ERROR_MODEL_STORE_DISK_FULL": 507,
        }.get(exc.status, 400)
        return api_error(exc.status, exc.detail, status_code=status_code)

    def engine_error(exc: EngineError) -> HTTPException:
        status_code = {
            "ERROR_MODEL_NOT_FOUND": 404,
            "ERROR_ENGINE_MODEL_NOT_LOADED": 404,
            "ERROR_ENGINE_BUSY": 409,
            "ERROR_PERMISSION_DENIED": 403,
            "ERROR_ENGINE_MODEL_TOO_LARGE": 507,
            "ERROR_ENGINE_BINARY_NOT_FOUND": 503,
            "ERROR_ENGINE_START_FAILED": 503,
            "ERROR_ENGINE_START_TIMEOUT": 504,
        }.get(exc.status, 400)
        return api_error(exc.status, exc.detail, status_code=status_code)

    @app.get("/engine/ps")
    def engine_ps() -> dict:
        return {**ENGINE_SCHEDULER.ps(cfg), "engine": engine_status(cfg)}

    @app.post("/engine/load")
    def engine_load(req: EngineLoadRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return ENGINE_SCHEDULER.load(req.model, cfg)
        except EngineError as exc:
            raise engine_error(exc) from exc

    @app.post("/engine/unload")
    def engine_unload(req: EngineUnloadRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return ENGINE_SCHEDULER.unload(req.model, cfg)
        except EngineError as exc:
            raise engine_error(exc) from exc

    @app.get("/engine/models")
    def engine_models() -> dict:
        try:
            return list_models(cfg)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.post("/engine/models/import")
    def engine_model_import(req: ModelImportRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return import_model(req.path, req.name, cfg, replace=req.replace, capabilities=req.capabilities, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.post("/engine/models/copy")
    def engine_model_copy(req: ModelCopyRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return copy_model(req.source, req.destination, cfg, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/engine/models/{ref:path}")
    def engine_model(ref: str) -> dict:
        try:
            return show_model(ref, cfg)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.delete("/engine/models/{ref:path}")
    def engine_model_remove(ref: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return remove_model(ref, cfg, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/offline-manifest")
    def offline_manifest(offline: bool = False) -> dict:
        return build_offline_manifest(system_offline=offline, cfg=cfg)

    # Connectors (Phase 4c): MCP servers the operator added. Saving never runs one; "refresh" asks it for its tools.
    def connector_error(exc: ConnectorError) -> HTTPException:
        return api_error(exc.status, exc.detail, status_code=exc.http_status)

    @app.get("/connectors")
    def connectors_list(_auth: dict = Depends(require_auth)) -> dict:
        return list_connectors(cfg)

    @app.post("/connectors")
    def connectors_create(req: ConnectorRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "CONNECTOR_SAVED", "connector": save_connector(None, req.model_dump(exclude_none=True), cfg)}
        except ConnectorError as exc:
            raise connector_error(exc) from exc

    @app.patch("/connectors/{server_id}")
    def connectors_update(server_id: str, req: ConnectorRequest, _auth: dict = Depends(require_auth)) -> dict:
        changes = req.model_dump(exclude_none=True)
        changes.pop("transport", None)  # a connector's transport is fixed when it is added
        try:
            return {"status": "CONNECTOR_SAVED", "connector": save_connector(server_id, changes, cfg)}
        except ConnectorError as exc:
            raise connector_error(exc) from exc

    @app.delete("/connectors/{server_id}")
    def connectors_delete(server_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return delete_connector(server_id, cfg)
        except ConnectorError as exc:
            raise connector_error(exc) from exc

    @app.post("/connectors/{server_id}/refresh")
    def connectors_refresh(server_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "CONNECTOR_TOOLS_REFRESHED", "connector": refresh_tools(server_id, cfg)}
        except ConnectorError as exc:
            raise connector_error(exc) from exc

    # Scheduled tasks (Phase 4a): a prompt Mucaro sends to its own chat on a cadence, while it is running.
    def schedule_error(exc: ScheduleError) -> HTTPException:
        return api_error(exc.status, exc.detail, status_code=exc.http_status)

    @app.get("/schedules")
    def schedules_list(_auth: dict = Depends(require_auth)) -> dict:
        return {"status": "SCHEDULES_OK", "schedules": list_schedules(cfg), "scheduler_running": cfg.scheduler_enabled}

    @app.post("/schedules")
    def schedules_create(req: ScheduleRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            schedule = create_schedule(
                title=req.title, prompt=req.prompt, mode=req.mode,
                cadence=req.cadence.model_dump(exclude_none=True), options=req.options.model_dump(), cfg=cfg,
            )
        except ScheduleError as exc:
            raise schedule_error(exc) from exc
        return {"status": "SCHEDULE_CREATED", "schedule": schedule}

    @app.patch("/schedules/{schedule_id}")
    def schedules_update(schedule_id: str, req: ScheduleUpdate, _auth: dict = Depends(require_auth)) -> dict:
        changes = req.model_dump(exclude_none=True)
        if req.cadence is not None:
            changes["cadence"] = req.cadence.model_dump(exclude_none=True)
        try:
            schedule = update_schedule(schedule_id, changes, cfg)
        except ScheduleError as exc:
            raise schedule_error(exc) from exc
        return {"status": "SCHEDULE_UPDATED", "schedule": schedule}

    @app.delete("/schedules/{schedule_id}")
    def schedules_delete(schedule_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "SCHEDULE_DELETED", **delete_schedule(schedule_id, cfg)}
        except ScheduleError as exc:
            raise schedule_error(exc) from exc

    @app.post("/schedules/{schedule_id}/run")
    def schedules_run_now(schedule_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "SCHEDULE_RUN_REQUESTED", **run_now(schedule_id, cfg)}
        except ScheduleError as exc:
            raise schedule_error(exc) from exc

    @app.get("/work-runs/modes")
    def work_run_modes() -> dict:
        return available_modes()

    @app.post("/conversations/{conversation_id}/messages")
    def post_message(conversation_id: str, req: MessageRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return submit_message(
                conversation_id,
                req.prompt,
                mode=req.mode,
                options=req.options.model_dump(),
                idempotency_key=req.idempotency_key,
                interrupt=req.interrupt,
                dismiss_pending_question=req.dismiss_pending_question,
                attachment_ids=req.attachment_ids,
                cfg=cfg,
            )
        except RunError as exc:
            raise run_error(exc) from exc

    @app.get("/conversations/{conversation_id}/attachments")
    def conversation_attachments(conversation_id: str) -> dict:
        try:
            return {"status": "ATTACHMENTS_OK", "attachments": list_attachments(conversation_id, cfg)}
        except AttachmentError as exc:
            raise api_error(exc.status, exc.detail) from exc

    @app.post("/conversations/{conversation_id}/attachments")
    async def upload_attachment(conversation_id: str, upload: UploadFile = File(...), _auth: dict = Depends(require_auth)) -> dict:
        """Store one file for this chat. It is sent to a model only when a message names it."""
        if get_conversation(conversation_id, cfg) is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)
        content = await read_limited_upload(upload, MAX_PDF_BYTES)
        try:
            meta = save_attachment(conversation_id, upload.filename, content, cfg)
        except AttachmentError as exc:
            too_large = exc.status == "ERROR_ATTACHMENT_TOO_LARGE"
            raise api_error(exc.status, exc.detail, status_code=413 if too_large else 400) from exc
        return {"status": "ATTACHMENT_SAVED", "attachment": meta}

    @app.get("/conversations/{conversation_id}/attachments/{attachment_id}")
    def attachment_content(conversation_id: str, attachment_id: str) -> Response:
        """The stored bytes of an image attachment, for its thumbnail. Other kinds are not served back."""
        try:
            path, meta = attachment_file(conversation_id, attachment_id, cfg)
        except AttachmentError as exc:
            raise api_error(exc.status, exc.detail, status_code=404) from exc
        if meta["kind"] != "image":
            raise api_error("ERROR_ATTACHMENT_NOT_PREVIEWABLE", "Only image attachments have a preview.", status_code=404)
        return Response(
            content=path.read_bytes(),
            media_type=meta["media_type"],
            headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600",
                     "Content-Security-Policy": "default-src 'none'; sandbox"},
        )

    @app.patch("/conversations/{conversation_id}/messages/{message_key}")
    def edit_message(
        conversation_id: str,
        message_key: str,
        req: MessageEditRequest,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        conversation_payload = get_conversation(conversation_id, cfg)
        if conversation_payload is None:
            raise api_error("ERROR_CONVERSATION_NOT_FOUND", "Conversation not found.", status_code=404)

        if message_key.startswith("turn:"):
            turn_id = message_key.removeprefix("turn:")
            if not turn_id or not any(turn.get("turn_id") == turn_id for turn in conversation_payload.get("turns", [])):
                raise api_error("ERROR_MESSAGE_NOT_FOUND", "Message not found.", status_code=404)
        else:
            match = re.fullmatch(r"run:([^:]+):(user|assistant)", message_key)
            if match is None:
                raise api_error("ERROR_MESSAGE_KEY_INVALID", "Message key is not valid.")
            run_id = match.group(1)
            try:
                run = get_run(run_id, cfg)
            except RunError as exc:
                raise api_error("ERROR_MESSAGE_NOT_FOUND", "Message not found.", status_code=404) from exc
            if run.get("conversation_id") != conversation_id:
                raise api_error("ERROR_MESSAGE_NOT_FOUND", "Message not found.", status_code=404)

        try:
            edit = edit_conversation_message(
                conversation_id,
                message_key,
                req.content,
                req.expected_revision,
                cfg,
            )
        except ConversationMessageEditError as exc:
            conflict = exc.status in {"ERROR_MESSAGE_EDIT_REVISION_CONFLICT", "ERROR_MESSAGE_EDITS_INVALID"}
            missing = exc.status == "ERROR_CONVERSATION_NOT_FOUND"
            raise api_error(exc.status, exc.detail, status_code=404 if missing else 409 if conflict else 400) from exc
        return {"status": "MESSAGE_EDITED", "message_edit": edit}

    @app.get("/conversations/{conversation_id}/runs")
    def conversation_runs(conversation_id: str, limit: int = 50) -> dict:
        return list_runs(conversation_id=conversation_id, limit=limit, cfg=cfg)

    @app.get("/work-runs")
    def work_runs(state: str | None = None, limit: int = 20, before_seq: int | None = None) -> dict:
        states = [item for item in (state or "").split(",") if item] or None
        return list_runs(states=states, limit=limit, before_seq=before_seq, cfg=cfg)

    @app.get("/work-runs/{run_id}")
    def work_run(run_id: str) -> dict:
        try:
            return {"status": "RUN_OK", "run": get_run(run_id, cfg), "envelope": run_envelope(run_id, cfg)}
        except RunError as exc:
            raise run_error(exc) from exc

    @app.get("/work-runs/{run_id}/events")
    def work_run_events(run_id: str, after: int = 0, limit: int = 500) -> dict:
        try:
            # Read state before events: every event of a run already terminal at this read is included.
            run = get_run(run_id, cfg)
            events = list_run_events(run_id, after_seq=after, limit=limit, cfg=cfg)
            return {"status": "RUN_EVENTS_OK", "run": run, "events": events}
        except RunError as exc:
            raise run_error(exc) from exc

    @app.get("/work-runs/{run_id}/events/stream")
    def work_run_event_stream(run_id: str, after: int = 0, last_event_id: str | None = Header(default=None)) -> StreamingResponse:
        try:
            get_run(run_id, cfg)
        except RunError as exc:
            raise run_error(exc) from exc
        start = int(last_event_id) if last_event_id and last_event_id.isdigit() else after
        return StreamingResponse(astream_run_events(run_id, start, cfg), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/work-runs/{run_id}/stop")
    def stop_work_run(run_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "RUN_STOP_REQUESTED", "run": stop_run(run_id, cfg=cfg)}
        except RunError as exc:
            raise run_error(exc) from exc

    @app.patch("/work-runs/{run_id}")
    def edit_work_run(run_id: str, req: RunEditRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "RUN_EDITED", "run": edit_queued_run(run_id, req.prompt, expected_version=req.expected_version, cfg=cfg)}
        except RunError as exc:
            raise run_error(exc) from exc

    @app.get("/runs")
    def runs(limit: int | None = None, cursor: str | None = None) -> dict:
        # Without limit or cursor the full history is returned exactly as before; with them, one page and next_cursor.
        if limit is None and cursor is None:
            return {"runs": list_payloads("runs", cfg.sqlite_path)}
        if cursor is not None and not cursor.isdigit():
            raise api_error("ERROR_INVALID_CURSOR", "Cursor is not valid for this list.")
        rows, next_rowid = list_payloads_page(
            "runs", after_rowid=int(cursor or 0), limit=max(1, min(int(limit or 50), 200)), sqlite_path=cfg.sqlite_path
        )
        return {"runs": rows, "next_cursor": str(next_rowid) if next_rowid is not None else None}

    @app.get("/runs/summary")
    def run_summary() -> dict:
        rows = list_payloads("runs", cfg.sqlite_path)
        citation_ok = sum(1 for run in rows if run.get("citation_status") == "CITATION_OK")
        by_strategy: dict[str, int] = {}
        for run in rows:
            strategy = str(run.get("retrieval_strategy") or "unknown")
            by_strategy[strategy] = by_strategy.get(strategy, 0) + 1
        return {
            "status": "RUN_HISTORY_OK",
            "run_count": len(rows),
            "citation_ok": citation_ok,
            "citation_error": len(rows) - citation_ok,
            "by_retrieval_strategy": by_strategy,
            "latest_run_id": rows[-1].get("run_id") if rows else None,
        }

    @app.get("/runs/{run_id}")
    def run_detail(run_id: str) -> dict:
        run = get_payload("runs", "run_id", run_id, cfg.sqlite_path)
        if run is not None:
            return run
        raise api_error("ERROR_RUN_NOT_FOUND", "Run not found.", status_code=404, run_id=run_id)

    @app.get("/memory")
    def memory() -> dict:
        return list_memory_items(cfg)

    @app.post("/memory")
    def remember(req: MemoryCreateRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return remember_memory_item(
                req.content,
                cfg,
                kind=req.kind,
                source="api",
                scope=req.scope,
                scope_id=req.scope_id,
            )
        except MemoryError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.patch("/memory/{memory_id}")
    def update_memory(memory_id: str, req: MemoryUpdateRequest, _auth: dict = Depends(require_auth)) -> dict:
        result = set_memory_enabled(memory_id, req.enabled, cfg)
        if result["status"] == "ERROR_MEMORY_NOT_FOUND":
            raise api_error("ERROR_MEMORY_NOT_FOUND", "Memory item not found.", status_code=404, memory_id=memory_id)
        if result["status"] == "ERROR_MEMORY_SCOPE_INVALID":
            raise api_error(
                "ERROR_MEMORY_SCOPE_INVALID",
                "Stored memory scope is malformed and must be repaired before mutation.",
                status_code=409,
                memory_id=memory_id,
            )
        return result

    @app.delete("/memory/{memory_id}")
    def delete_memory(memory_id: str, _auth: dict = Depends(require_auth)) -> dict:
        result = delete_memory_item(memory_id, cfg)
        if result["status"] == "ERROR_MEMORY_NOT_FOUND":
            raise api_error("ERROR_MEMORY_NOT_FOUND", "Memory item not found.", status_code=404, memory_id=memory_id)
        return result

    @app.get("/memory/export")
    def memory_export() -> dict:
        return export_memory(cfg)

    @app.get("/tools")
    def tools() -> dict:
        return list_tools()

    @app.get("/tools/requests")
    def tool_requests() -> dict:
        return list_tool_calls(cfg)

    @app.post("/tools/requests")
    def create_tool_request(req: ToolCallRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return request_tool_call(req.tool_name, req.arguments, cfg=cfg, requested_by="api", reason=req.reason)
        except ToolRuntimeError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/tools/requests/{tool_call_id}/approve")
    def approve_tool_request(
        tool_call_id: str,
        req: ToolDecisionRequest | None = None,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return resume_for_tool_call(approve_tool_call(
                tool_call_id,
                cfg=cfg,
                approved_by="api",
                reason=req.reason if req else None,
                expected_arguments_sha256=req.arguments_sha256 if req else None,
            ))
        except ToolRuntimeError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/tools/requests/{tool_call_id}/deny")
    def deny_tool_request(
        tool_call_id: str,
        req: ToolDecisionRequest | None = None,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return resume_for_tool_call(deny_tool_call(
                tool_call_id,
                cfg=cfg,
                denied_by="api",
                reason=req.reason if req else None,
                expected_arguments_sha256=req.arguments_sha256 if req else None,
            ))
        except ToolRuntimeError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/tools/requests/{tool_call_id}/run")
    def run_tool_request(tool_call_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return run_tool_call(tool_call_id, cfg=cfg, executed_by="api")
        except ToolRuntimeError as exc:
            raise api_error(exc.status, exc.detail, status_code=400) from exc

    @app.post("/tools/requests/{tool_call_id}/cancel")
    def cancel_tool_request(
        tool_call_id: str,
        req: ToolDecisionRequest | None = None,
        _auth: dict = Depends(require_auth),
    ) -> dict:
        try:
            return resume_for_tool_call(cancel_tool_call(tool_call_id, cfg=cfg, cancelled_by="api", reason=req.reason if req else None))
        except ToolRuntimeError as exc:
            raise api_error(exc.status, exc.detail, status_code=409 if exc.status != "ERROR_TOOL_CALL_NOT_FOUND" else 404) from exc

    @app.get("/tools/summary")
    def tool_summary() -> dict:
        calls = list_tool_calls(cfg)["tool_calls"]
        return {"status": "TOOL_SUMMARY_OK", **summarize_tool_calls(calls), "audit_chain": verify_tool_audit_chain(cfg)}

    @app.get("/tools/audit")
    def tool_audit() -> dict:
        return list_tool_audit_events(cfg)

    @app.get("/audit")
    def governance_audit(event: str | None = None, limit: int = 200) -> dict:
        """Source acquisition and permission changes (TGT-035), with every chained log's verification."""
        payload = list_governance_events(cfg, event=event, limit=max(0, min(limit, 1000)))
        payload["chains"] = {
            "governance": payload["chain"],
            "tools": verify_tool_audit_chain(cfg),
            "permission_leases": verify_permission_lease_audit_chain(cfg),
        }
        return payload

    @app.get("/workspaces")
    def workspaces() -> dict:
        return {"status": "WORKSPACES_OK", "workspaces": list_workspace_profiles(cfg)}

    @app.post("/workspaces")
    def save_workspace(req: WorkspaceProfileRequest, _auth: dict = Depends(require_auth)) -> dict:
        result = upsert_workspace_profile(req.name, cfg, notes=req.notes)
        if result["status"].startswith("ERROR_"):
            raise api_error(result["status"], "Workspace profile could not be saved.")
        return result

    @app.get("/exports/{run_id}")
    def exports(run_id: str) -> dict:
        path = export_file_path(run_id, "json", cfg)
        if path is None:
            raise api_error("ERROR_EXPORT_NOT_FOUND", "Export not found.", status_code=404, run_id=run_id)
        return {"run_id": run_id, "path": str(path), "content": path.read_text(encoding="utf-8")}

    @app.get("/exports/{run_id}/files/{kind}")
    def export_file(run_id: str, kind: str) -> FileResponse:
        path = export_file_path(run_id, kind, cfg)
        if path is None:
            raise api_error("ERROR_EXPORT_NOT_FOUND", "Export not found.", status_code=404, run_id=run_id, kind=kind)
        return FileResponse(path, media_type=EXPORT_FILES[kind][1], filename=path.name)

    @app.post("/validate")
    def validate() -> dict:
        return validate_project_json(cfg)

    frontend_dist = cfg.project_root / "frontend" / "dist"
    if frontend_dist.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dist), html=True), name="frontend")
    return app


app = create_app(settings)
