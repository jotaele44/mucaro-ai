"""Memory, governed tool calls and the audit log.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ..auth import client_is_remote
from ..governance_audit import list_governance_events
from ..main import api_error
from ..memory import (
    MemoryError,
    delete_memory_item,
    export_memory,
    list_memory_items,
    remember_memory_item,
    set_memory_enabled,
)
from ..models import MemoryCreateRequest, MemoryUpdateRequest, ToolCallRequest, ToolDecisionRequest
from ..permission_leases import verify_permission_lease_audit_chain
from ..personalization import (
    MAX_INSTRUCTIONS_CHARS,
    PersonalizationError,
    RevisionConflict,
    read_instructions,
    save_instructions,
)
from ..tools import (
    ToolRuntimeError,
    approve_tool_call,
    cancel_tool_call,
    deny_tool_call,
    list_tool_audit_events,
    list_tool_calls,
    list_tools,
    request_tool_call,
    run_tool_call,
    summarize_tool_calls,
    verify_tool_audit_chain,
)
from ._context import RouteContext


class CustomInstructionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    instructions: str = Field(max_length=MAX_INSTRUCTIONS_CHARS)
    enabled: StrictBool
    expected_revision: StrictInt = Field(ge=0)


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    resume_for_tool_call = ctx.resume_for_tool_call

    def require_local_client(request: Request) -> None:
        # Custom instructions are read and changed on this computer only, never from a phone or another computer,
        # even one that holds the access token.
        if client_is_remote(request.scope):
            raise api_error("ERROR_CUSTOM_INSTRUCTIONS_LOCAL_ONLY", "Edit custom instructions on this computer.", status_code=403)

    @app.get("/memory/custom-instructions")
    def custom_instructions(request: Request, _auth: dict = Depends(require_auth)) -> dict:
        require_local_client(request)
        try:
            return read_instructions(cfg)
        except PersonalizationError as exc:
            raise api_error("ERROR_CUSTOM_INSTRUCTIONS_READ", str(exc), status_code=409) from exc

    @app.put("/memory/custom-instructions")
    def update_custom_instructions(req: CustomInstructionsRequest, request: Request, _auth: dict = Depends(require_auth)) -> dict:
        require_local_client(request)
        try:
            return save_instructions(req.instructions, req.enabled, req.expected_revision, cfg)
        except RevisionConflict as exc:
            raise api_error("ERROR_CUSTOM_INSTRUCTIONS_REVISION_CONFLICT", str(exc), status_code=409) from exc
        except PersonalizationError as exc:
            raise api_error("ERROR_CUSTOM_INSTRUCTIONS_SAVE", str(exc), status_code=400) from exc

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
