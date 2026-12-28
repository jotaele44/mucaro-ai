"""Ingest, directory permissions, sources, chunks and one-shot ask.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, File, UploadFile
from fastapi.concurrency import run_in_threadpool

from .. import main as _main
from ..ingestion import (
    IngestLimitError,
    delete_source,
    get_chunks,
    get_index_status,
    get_sources,
    ingest_folder,
    reindex_sources,
)
from ..main import api_error, read_limited_upload, sanitize_upload_filename
from ..models import AskRequest, DirectoryPermissionRequest, IngestPathRequest
from ..parser import ParseError
from ..permissions import (
    DirectoryPermissionError,
    check_directory_permission,
    grant_directory,
    load_directory_grants,
    revoke_directory,
)
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    @app.post("/ingest")
    async def ingest(upload: UploadFile = File(...), _auth: dict = Depends(require_auth)) -> dict:
        safe_name = sanitize_upload_filename(upload.filename)
        target = cfg.input_dir / safe_name
        content = await read_limited_upload(upload, cfg.max_upload_bytes)
        target.write_bytes(content)
        try:
            # Parsing and indexing are blocking work: keep them off the event loop so other requests are served.
            return await run_in_threadpool(_main.ingest_file, target, cfg)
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
            result = ingest_folder(path, cfg) if path.is_dir() else _main.ingest_file(path, cfg)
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
        return _main.answer_question(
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
