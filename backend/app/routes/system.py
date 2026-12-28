"""Health, configuration and security status.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import FastAPI, Request

from ..auth import auth_status, client_is_remote
from ..security import build_security_report
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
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
