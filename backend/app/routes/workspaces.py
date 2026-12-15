"""Workspaces, exports and validation.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse

from ..exports import EXPORT_FILES, export_file_path
from ..main import api_error
from ..models import WorkspaceProfileRequest
from ..validation import validate_project_json
from ..workspaces import list_workspace_profiles, upsert_workspace_profile
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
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
