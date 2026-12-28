"""Mucarito Agent: read-only views over runs, schedules and approvals. Decisions use the existing endpoints."""
from __future__ import annotations

from fastapi import Depends, FastAPI

from ..agent_overview import agent_approvals, agent_overview
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth

    @app.get("/agent/overview")
    def agent_overview_route(_auth: dict = Depends(require_auth)) -> dict:
        return agent_overview(cfg)

    @app.get("/agent/approvals")
    def agent_approvals_route(_auth: dict = Depends(require_auth)) -> dict:
        return agent_approvals(cfg)
