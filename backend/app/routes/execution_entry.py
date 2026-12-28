"""Execution-entry artifacts and decisions.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI

from ..conversations import get_conversation
from ..execution_entry import (
    ExecutionEntryError,
    create_entry_artifact,
    current_conversation_entry_context,
    decide_entry,
    entry_labels,
    get_entry_artifact,
    get_entry_decision,
    resume_interrupted_entry_decision,
    transition_entry_artifact,
)
from ..main import api_error
from ..models import (
    ExecutionEntryCreateRequest,
    ExecutionEntryDecisionRequest,
    ExecutionEntryResumeRequest,
    ExecutionEntryStateRequest,
)
from ..work_runs import RunError
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    execution_entry_actor = ctx.execution_entry_actor
    execution_entry_error = ctx.execution_entry_error
    require_auth = ctx.require_auth
    run_error = ctx.run_error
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
