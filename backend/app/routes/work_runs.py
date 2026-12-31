"""Work runs, conversation messages and attachments, and answer-run history.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

import re

from fastapi import Depends, FastAPI, File, Header, UploadFile
from fastapi.responses import Response, StreamingResponse

from ..attachments import MAX_PDF_BYTES, AttachmentError, attachment_file, list_attachments, save_attachment
from ..conversations import ConversationMessageEditError, edit_conversation_message, get_conversation
from ..db import get_payload, list_payloads, list_payloads_page
from ..main import api_error, read_limited_upload
from ..models import MessageEditRequest, MessageRequest, NextVectorStartRequest, RunEditRequest
from ..work_runs import (
    RunError,
    astream_run_events,
    available_modes,
    edit_queued_run,
    get_run,
    list_run_events,
    list_runs,
    pause_run,
    resume_run,
    retry_run,
    run_envelope,
    start_next_vector,
    stop_run,
    submit_message,
)
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    run_error = ctx.run_error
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

    @app.post("/conversations/{conversation_id}/next-vector")
    def post_next_vector(conversation_id: str, req: NextVectorStartRequest, _auth: dict = Depends(require_auth)) -> dict:
        """Start a next vector this chat was offered. The server reads the prompt from the stored proposal."""
        try:
            return start_next_vector(
                conversation_id,
                req.run_id,
                req.vector_sha256,
                choice=req.choice,
                options=req.options.model_dump(),
                idempotency_key=req.idempotency_key,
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

    @app.post("/work-runs/{run_id}/pause")
    def pause_work_run(run_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            run = pause_run(run_id, cfg=cfg)
        except RunError as exc:
            raise run_error(exc) from exc
        return {"status": "RUN_PAUSED" if run["state"] == "PAUSED" else "RUN_PAUSE_REQUESTED", "run": run}

    @app.post("/work-runs/{run_id}/resume")
    def resume_work_run(run_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "RUN_RESUMED", "run": resume_run(run_id, cfg=cfg)}
        except RunError as exc:
            raise run_error(exc) from exc

    @app.post("/work-runs/{run_id}/retry")
    def retry_work_run(run_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            result = retry_run(run_id, cfg=cfg)
        except RunError as exc:
            raise run_error(exc) from exc
        return {"status": "RUN_RETRY_SUBMITTED" if result["status"] == "RUN_SUBMITTED" else "RUN_RETRY_ALREADY_SUBMITTED", "run": result["run"], "retry_of": run_id}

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
