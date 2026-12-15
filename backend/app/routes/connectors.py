"""Connectors (MCP servers) and schedules.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException

from ..main import api_error
from ..mcp_servers import ConnectorError, delete_connector, list_connectors, refresh_tools, save_connector
from ..models import ConnectorRequest, ScheduleRequest, ScheduleUpdate
from ..schedules import ScheduleError, create_schedule, delete_schedule, list_schedules, run_now, update_schedule
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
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
