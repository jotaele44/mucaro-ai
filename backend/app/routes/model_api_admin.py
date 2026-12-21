"""Settings routes for the model API (SD-016): its on/off switch and its keys.

These are routes of Mucaro itself, behind the operator token. They are not part of the model API application, are
not agent tools, and a model API key does not open them.
"""
from __future__ import annotations

from typing import Any

from fastapi import Depends, FastAPI, HTTPException

from .. import model_api_keys, model_api_settings
from ..models import ModelApiKeyRequest, ModelApiSwitchRequest
from ._context import RouteContext

_HTTP_STATUS = {
    "ERROR_MODEL_API_PORT_UNAVAILABLE": 409,
    "ERROR_MODEL_API_NOT_PERMITTED": 403,
    "ERROR_MODEL_API_NOT_WITH_RELOAD": 409,
    "ERROR_MODEL_API_KEY_NOT_FOUND": 404,
    "ERROR_MODEL_API_KEY_LIMIT": 409,
    "ERROR_MODEL_API_KEYS_UNREADABLE": 500,
    "ERROR_MODEL_API_START_FAILED": 503,
}


def _refusal(exc: Any) -> HTTPException:
    return HTTPException(status_code=_HTTP_STATUS.get(exc.status, 400), detail={"status": exc.status, "detail": exc.detail})


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth

    def overview() -> dict[str, Any]:
        try:
            keys = [row for row in model_api_keys.list_keys(cfg)["keys"] if row.get("active")]
        except model_api_keys.ModelApiKeyError as exc:
            raise _refusal(exc) from exc
        return {**model_api_settings.describe(cfg), "keys": keys}

    @app.get("/model-api")
    def model_api_overview(_auth: dict = Depends(require_auth)) -> dict:
        return overview()

    @app.put("/model-api")
    def model_api_switch(req: ModelApiSwitchRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            model_api_settings.apply(req.enabled, req.port, cfg, actor="api")
        except model_api_settings.ModelApiSettingsError as exc:
            raise _refusal(exc) from exc
        return overview()

    @app.post("/model-api/keys")
    def model_api_key_create(req: ModelApiKeyRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return model_api_keys.create_key(req.name, req.scopes, cfg, actor="api")
        except model_api_keys.ModelApiKeyError as exc:
            raise _refusal(exc) from exc

    @app.delete("/model-api/keys/{key_id}")
    def model_api_key_revoke(key_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return model_api_keys.revoke_key(key_id, cfg, actor="api")
        except model_api_keys.ModelApiKeyError as exc:
            raise _refusal(exc) from exc
