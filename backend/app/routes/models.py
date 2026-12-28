"""Model providers, speech, local engines and the offline manifest.

Moved verbatim from create_app; registered in the original order by main.create_app."""
from __future__ import annotations

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from .. import main as _main
from ..main import api_error, read_limited_upload
from ..model_download import PULLS, discard_partials, list_partials
from ..model_engine import EngineError, engine_status
from ..model_router import ModelProviderError, list_model_providers, probe_model_server
from ..model_scheduler import SCHEDULER as ENGINE_SCHEDULER
from ..model_settings import ModelSettingsError, public_model_settings, save_model_settings
from ..model_store import ModelStoreError, copy_model, import_model, list_models, remove_model, show_model
from ..models import (
    EngineLoadRequest,
    EngineUnloadRequest,
    ModelCopyRequest,
    ModelImportRequest,
    ModelProbeRequest,
    ModelPullRequest,
    ModelSettingsRequest,
)
from ..offline import build_offline_manifest
from ..transcription import TranscriptionError, speech_status, transcribe
from ._context import RouteContext


def register(app: FastAPI, ctx: RouteContext) -> None:
    cfg = ctx.cfg
    require_auth = ctx.require_auth
    @app.get("/models")
    def models() -> dict:
        return {
            "status": "MODEL_PROVIDERS_OK",
            "providers": list_model_providers(cfg),
            "settings": public_model_settings(cfg),
        }

    @app.put("/models/settings")
    def update_model_settings(req: ModelSettingsRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            saved = save_model_settings(req.model_dump(exclude_none=True), cfg)
        except ModelSettingsError as exc:
            raise api_error(exc.status, exc.detail) from exc
        return {"status": "MODEL_SETTINGS_SAVED", "settings": saved, "providers": list_model_providers(cfg)}

    @app.get("/speech")
    def speech() -> dict:
        return {"status": "SPEECH_STATUS_OK", **speech_status(cfg)}

    @app.post("/transcribe")
    async def transcribe_audio(
        audio: UploadFile = File(...),
        language: str | None = Form(default=None),
        _auth: dict = Depends(require_auth),
    ) -> dict:
        data = await read_limited_upload(audio, _main.MAX_AUDIO_BYTES)
        try:
            # The request to the speech server blocks, so it runs off the event loop.
            result = await run_in_threadpool(transcribe, data, audio.content_type, language=language, cfg=cfg)
        except TranscriptionError as exc:
            raise api_error(exc.status, exc.detail, status_code=exc.http_status) from exc
        return {"status": "TRANSCRIBED", **result}

    @app.post("/models/probe")
    def probe_models(req: ModelProbeRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return probe_model_server(req.base_url, api_key=req.api_key or None, cfg=cfg)
        except ModelSettingsError as exc:
            raise api_error(exc.status, exc.detail) from exc
        except ModelProviderError as exc:
            raise api_error(exc.status, exc.detail, status_code=403) from exc

    def model_store_error(exc: ModelStoreError) -> HTTPException:
        status_code = {
            "ERROR_MODEL_NOT_FOUND": 404,
            "ERROR_MODEL_EXISTS": 409,
            "ERROR_MODEL_IMPORT_NOT_PERMITTED": 403,
            "ERROR_MODEL_STORE_DISK_FULL": 507,
            "ERROR_MODEL_PULL_NOT_PERMITTED": 403,
            "ERROR_MODEL_PULL_BUSY": 409,
            "ERROR_MODEL_PULL_JOB_NOT_FOUND": 404,
        }.get(exc.status, 400)
        return api_error(exc.status, exc.detail, status_code=status_code)

    def engine_error(exc: EngineError) -> HTTPException:
        status_code = {
            "ERROR_MODEL_NOT_FOUND": 404,
            "ERROR_ENGINE_MODEL_NOT_LOADED": 404,
            "ERROR_ENGINE_BUSY": 409,
            "ERROR_PERMISSION_DENIED": 403,
            "ERROR_ENGINE_MODEL_TOO_LARGE": 507,
            "ERROR_ENGINE_BINARY_NOT_FOUND": 503,
            "ERROR_ENGINE_START_FAILED": 503,
            "ERROR_ENGINE_START_TIMEOUT": 504,
        }.get(exc.status, 400)
        return api_error(exc.status, exc.detail, status_code=status_code)

    @app.get("/engine/ps")
    def engine_ps() -> dict:
        return {**ENGINE_SCHEDULER.ps(cfg), "engine": engine_status(cfg)}

    @app.post("/engine/load")
    def engine_load(req: EngineLoadRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return ENGINE_SCHEDULER.load(req.model, cfg)
        except EngineError as exc:
            raise engine_error(exc) from exc

    @app.post("/engine/unload")
    def engine_unload(req: EngineUnloadRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return ENGINE_SCHEDULER.unload(req.model, cfg)
        except EngineError as exc:
            raise engine_error(exc) from exc

    @app.get("/engine/models")
    def engine_models() -> dict:
        try:
            return list_models(cfg)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.post("/engine/models/import")
    def engine_model_import(req: ModelImportRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return import_model(req.path, req.name, cfg, replace=req.replace, capabilities=req.capabilities, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.post("/engine/models/copy")
    def engine_model_copy(req: ModelCopyRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return copy_model(req.source, req.destination, cfg, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    # A pull is an operator action only: every route that starts, stops or discards one needs the operator
    # token, and the source is always Hugging Face (the request cannot name another host).
    @app.post("/engine/models/pull")
    def engine_model_pull(req: ModelPullRequest, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "MODEL_PULL_STARTED", "pull": PULLS.start(req.source, cfg, name=req.name, replace=req.replace, actor="api")}
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/engine/pulls")
    def engine_pulls() -> dict:
        try:
            return {"status": "MODEL_PULLS_OK", "pulls": PULLS.list(), "partials": list_partials(cfg)}
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.post("/engine/pulls/discard-partials")
    def engine_pulls_discard(_auth: dict = Depends(require_auth)) -> dict:
        try:
            return discard_partials(cfg)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/engine/pulls/{pull_id}")
    def engine_pull(pull_id: str) -> dict:
        try:
            return {"status": "MODEL_PULL_OK", "pull": PULLS.get(pull_id)}
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/engine/pulls/{pull_id}/events/stream")
    def engine_pull_stream(pull_id: str, after: int = 0, last_event_id: str | None = Header(default=None)) -> StreamingResponse:
        try:
            PULLS.get(pull_id)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc
        start = int(last_event_id) if last_event_id and last_event_id.isdigit() else after
        return StreamingResponse(PULLS.stream(pull_id, start), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/engine/pulls/{pull_id}/cancel")
    def engine_pull_cancel(pull_id: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return {"status": "MODEL_PULL_CANCEL_REQUESTED", "pull": PULLS.cancel(pull_id)}
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/engine/models/{ref:path}")
    def engine_model(ref: str) -> dict:
        try:
            return show_model(ref, cfg)
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.delete("/engine/models/{ref:path}")
    def engine_model_remove(ref: str, _auth: dict = Depends(require_auth)) -> dict:
        try:
            return remove_model(ref, cfg, actor="api")
        except ModelStoreError as exc:
            raise model_store_error(exc) from exc

    @app.get("/offline-manifest")
    def offline_manifest(offline: bool = False) -> dict:
        return build_offline_manifest(system_offline=offline, cfg=cfg)
