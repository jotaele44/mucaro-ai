"""Projects (Mucarito Agent): persistent workspaces that link chats, schedules and sources."""
from __future__ import annotations

from fastapi import Depends, FastAPI

from ..main import api_error
from ..models import ProjectLinkRequest, ProjectRequest, ProjectUpdate
from ..projects import ProjectError, create_project, delete_project, get_project, list_projects, set_link, update_project
from ..work_runs import list_runs
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth

    def project_error(exc: ProjectError):
        return api_error(exc.status, exc.detail, status_code=exc.http_status)

    @app.get("/projects")
    def projects_list(_auth: dict = Depends(require_auth)) -> dict:
        return {"status": "PROJECTS_OK", "projects": list_projects(cfg)}

    @app.post("/projects")
    def projects_create(req: ProjectRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            project = create_project(name=req.name, instructions=req.instructions, repo=req.repo.model_dump() if req.repo else None, cfg=cfg)
        except ProjectError as exc:
            raise project_error(exc) from exc
        return {"status": "PROJECT_CREATED", "project": project}

    @app.get("/projects/{project_id}")
    def projects_get(project_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "PROJECT_OK", "project": get_project(project_id, cfg)}
        except ProjectError as exc:
            raise project_error(exc) from exc

    @app.patch("/projects/{project_id}")
    def projects_update(project_id: str, req: ProjectUpdate, _auth: dict = Depends(require_auth)) -> dict:
        changes = req.model_dump(exclude_unset=True)
        try:
            return {"status": "PROJECT_UPDATED", "project": update_project(project_id, changes, cfg)}
        except ProjectError as exc:
            raise project_error(exc) from exc

    @app.delete("/projects/{project_id}")
    def projects_delete(project_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "PROJECT_DELETED", **delete_project(project_id, cfg)}
        except ProjectError as exc:
            raise project_error(exc) from exc

    @app.post("/projects/{project_id}/links")
    def projects_link(project_id: str, req: ProjectLinkRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            project = set_link(project_id, req.kind, req.id, req.linked, cfg)
        except ProjectError as exc:
            raise project_error(exc) from exc
        return {"status": "PROJECT_LINK_UPDATED", "project": project}

    @app.get("/projects/{project_id}/runs")
    def projects_runs(project_id: str, limit: int = 20, before_seq: int | None = None, _auth: dict = Depends(require_auth)) -> dict:
        """The project's task history: the runs of its linked chats, newest first."""
        try:
            project = get_project(project_id, cfg)
        except ProjectError as exc:
            raise project_error(exc) from exc
        if not project["conversation_ids"]:
            return {"status": "RUNS_OK", "runs": [], "next_before_seq": None}
        return list_runs(conversation_ids=project["conversation_ids"], limit=limit, before_seq=before_seq, cfg=cfg)
