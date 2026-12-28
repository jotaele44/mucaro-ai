"""Conversations, their asks and interactions.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI

from .. import main as _main
from ..coding_container import _validate_coding_image as validate_coding_image
from ..coding_remote import github_remote_of
from ..coding_workspace import CodingWorkspaceError, resolve_repository
from ..container_runtime import ContainerRuntimeError
from ..conversations import (
    append_answer_turn,
    build_conversation_context,
    create_conversation,
    delete_conversation,
    get_conversation,
    list_conversations,
    list_conversations_page,
    rename_conversation,
    set_conversation_model,
    set_conversation_repo,
)
from ..github_pull_requests import REPO_PATTERN as GITHUB_REPO_PATTERN
from ..main import api_error
from ..model_router import model_provider_names
from ..models import (
    AskRequest,
    ConversationCreateRequest,
    ConversationModelConfig,
    ConversationRepoRequest,
    ConversationUpdateRequest,
    InteractionCreateRequest,
    InteractionDismissRequest,
    InteractionResolveRequest,
)
from ..response_flow import (
    InteractionError,
    create_interaction,
    dismiss_interaction,
    envelope_for_conversation,
    get_pending_interaction,
    list_interactions,
    resolve_interaction,
)
from ..work_runs import conversation_activity, idle_activity, list_runs, run_envelope
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    resume_for_interaction = ctx.resume_for_interaction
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
        answer = _main.answer_question(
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
