"""Ollama-format endpoints of the model API (SD-016): ``/api/chat``, ``/api/generate``, ``/api/tags`` and the rest.

Programs written for Ollama call these. The built-in engine speaks the OpenAI format, so each request is rewritten
into that format, sent through the same door as ``/v1`` (``model_api._open_upstream``: permission gate, model lease,
one restart before the first byte), and the reply is rewritten back, as one JSON object or as lines of JSON.

Like ``model_api``, this module adds no prompt and reads nothing but the model store and the engine scheduler. It
never downloads anything: ``/api/pull``, ``/api/create`` and ``/api/push`` answer with a refusal.

Not carried over from Ollama: ``keep_alive`` on a normal request, ``think``, ``logprobs``, ``num_ctx`` and other
load-time options (accepted and ignored); images and ``suffix`` (refused); ``load_duration`` is always 0.
"""
from __future__ import annotations

import asyncio
import importlib.metadata
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from . import model_api as core
from . import model_scheduler, model_store
from .config import Settings
from .model_engine import EngineError
from .model_store import ModelStoreError

NDJSON = "application/x-ndjson"
# Ollama option name -> the engine's request field. Options not listed here are dropped.
SAMPLING_OPTIONS = {
    "temperature": "temperature",
    "top_p": "top_p",
    "top_k": "top_k",
    "min_p": "min_p",
    "seed": "seed",
    "stop": "stop",
    "repeat_penalty": "repeat_penalty",
    "presence_penalty": "presence_penalty",
    "frequency_penalty": "frequency_penalty",
}
NOT_HERE = {
    "/api/pull": (
        "ERROR_MODEL_API_PULL_NOT_AVAILABLE",
        "Mucaro's model API does not download models. Download one in Mucaro's Settings or with 'mucaro pull'.",
    ),
    "/api/create": ("ERROR_MODEL_API_CREATE_NOT_AVAILABLE", "Mucaro's model API cannot create models."),
    "/api/push": ("ERROR_MODEL_API_PUSH_NOT_AVAILABLE", "Mucaro does not upload models."),
}


def _refuse(http_status: int, status: str, detail: str) -> core.ModelApiError:
    return core.ModelApiError(http_status, status, detail)


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _version() -> str:
    try:
        return importlib.metadata.version("mucaro-ai")
    except importlib.metadata.PackageNotFoundError:
        return "0.0.0"


async def _json_body(request: Request) -> dict[str, Any]:
    raw = await core._read_body(request)
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "The request body is not valid JSON.") from exc
    if not isinstance(payload, dict):
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "The request body must be a JSON object.")
    if "model" not in payload and isinstance(payload.get("name"), str):
        payload["model"] = payload["name"]  # older Ollama clients send the model as 'name'
    return payload


# -- what the store and the scheduler know, in Ollama's words --------------------------------------------------


def _bare_digest(digest: Any) -> str:
    return str(digest or "").replace("sha256:", "").replace("sha256-", "")


def _details(architecture: Any) -> dict[str, Any]:
    family = architecture if isinstance(architecture, str) else ""
    return {
        "parent_model": "",
        "format": "gguf",
        "family": family,
        "families": [family] if family else [],
        "parameter_size": "",
        "quantization_level": "",
    }


def _capability_names(capabilities: Any) -> list[str]:
    names = set(capabilities or [])
    if names == {"embedding.generate"}:
        return ["embedding"]
    return ["completion"] if "text.generate" in names else []


def _tags(cfg: Settings) -> list[dict[str, Any]]:
    try:
        rows = model_store.list_models(cfg)["models"]
    except (ModelStoreError, OSError):
        return []
    return [
        {
            "name": row["ref"],
            "model": row["ref"],
            "modified_at": row.get("created_at") or "",
            "size": int(row.get("size") or 0),
            "digest": _bare_digest(row.get("digest")),
            "details": _details(row.get("architecture")),
        }
        for row in rows
        if row.get("complete") and _capability_names(row.get("capabilities"))
    ]


def _manifest(payload: dict[str, Any], cfg: Settings) -> dict[str, Any]:
    name = payload.get("model")
    if not isinstance(name, str) or not name.strip():
        raise _refuse(400, "ERROR_MODEL_API_MODEL_REQUIRED", "The request must name a model in 'model'.")
    try:
        return model_store.load_manifest(name.strip(), cfg)
    except ModelStoreError as exc:
        raise _refuse(404, "ERROR_MODEL_API_MODEL_NOT_FOUND", f"model '{name}' not found") from exc


def _show(payload: dict[str, Any], cfg: Settings) -> dict[str, Any]:
    manifest = _manifest(payload, cfg)
    gguf = manifest.get("gguf") or {}
    architecture = gguf.get("architecture")
    info: dict[str, Any] = {}
    if isinstance(architecture, str) and architecture:
        info["general.architecture"] = architecture
        for field in ("context_length", "embedding_length", "block_count"):
            if gguf.get(field) is not None:
                info[f"{architecture}.{field}"] = gguf[field]
    return {
        "modelfile": "",
        "parameters": "",
        "template": "",
        "details": _details(architecture),
        "model_info": info,
        "capabilities": _capability_names(manifest.get("capabilities")),
        "modified_at": manifest.get("created_at") or "",
    }


def _ps(cfg: Settings) -> list[dict[str, Any]]:
    now = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    for entry in model_scheduler.SCHEDULER.ps(cfg)["loaded"]:
        if not entry.get("alive"):
            continue
        try:
            architecture = (model_store.load_manifest(entry["model"], cfg).get("gguf") or {}).get("architecture")
        except (ModelStoreError, OSError):
            architecture = None
        row = {
            "name": entry["model"],
            "model": entry["model"],
            "size": int(entry.get("size_bytes") or 0),
            "digest": _bare_digest(entry.get("digest")),
            "details": _details(architecture),
            "size_vram": 0,
            "context_length": int(entry.get("context_tokens") or 0),
        }
        if entry.get("unloads_in_seconds") is not None:
            row["expires_at"] = (now + timedelta(seconds=int(entry["unloads_in_seconds"]))).isoformat().replace("+00:00", "Z")
        rows.append(row)
    return rows


def _in_use(ref: str, cfg: Settings) -> tuple[bool, bool]:
    """Whether the model is loaded, and whether a request is using it right now."""
    for entry in model_scheduler.SCHEDULER.ps(cfg)["loaded"]:
        if entry["model"] == ref:
            return True, int(entry.get("in_use") or 0) > 0
    return False, False


def _delete(payload: dict[str, Any], actor: str, cfg: Settings) -> None:
    ref = str(_manifest(payload, cfg)["ref"])
    loaded, busy = _in_use(ref, cfg)
    if not busy and loaded:
        try:
            model_scheduler.SCHEDULER.unload(ref, cfg)
        except EngineError as exc:
            busy = exc.status == "ERROR_ENGINE_BUSY"
    if busy:
        raise _refuse(409, "ERROR_ENGINE_BUSY", f"'{ref}' is answering a request and was not deleted.")
    try:
        model_store.remove_model(ref, cfg, actor=actor)
    except ModelStoreError as exc:
        raise _refuse(404, "ERROR_MODEL_API_MODEL_NOT_FOUND", f"model '{ref}' not found") from exc


def _copy(payload: dict[str, Any], actor: str, cfg: Settings) -> None:
    source, destination = payload.get("source"), payload.get("destination")
    if not isinstance(source, str) or not source.strip() or not isinstance(destination, str) or not destination.strip():
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "The request must name 'source' and 'destination'.")
    try:
        model_store.copy_model(source.strip(), destination.strip(), cfg, actor=actor)
    except ModelStoreError as exc:
        if exc.status == "ERROR_MODEL_NOT_FOUND":
            raise _refuse(404, "ERROR_MODEL_API_MODEL_NOT_FOUND", f"model '{source}' not found") from exc
        raise _refuse(400, exc.status, f"The model could not be copied to '{destination}': {exc.status}.") from exc


# -- a request in Ollama's format, rewritten for the engine ---------------------------------------------------


def _sampling(payload: dict[str, Any]) -> dict[str, Any]:
    options = payload.get("options")
    if options is None:
        options = {}
    if not isinstance(options, dict):
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'options' must be a JSON object.")
    fields = {target: options[name] for name, target in SAMPLING_OPTIONS.items() if options.get(name) is not None}
    limit = options.get("num_predict")
    if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
        fields["max_tokens"] = limit
    wanted = payload.get("format")
    if wanted == "json":
        fields["response_format"] = {"type": "json_object"}
    elif isinstance(wanted, dict) and wanted:
        fields["response_format"] = {"type": "json_schema", "json_schema": {"name": "response", "schema": wanted}}
    elif wanted not in (None, ""):
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'format' must be \"json\" or a JSON schema.")
    return fields


def _messages(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'messages' must be a list.")
    messages: list[dict[str, Any]] = []
    waiting: list[tuple[str, str]] = []  # tool calls the assistant made that have no result yet: (id, tool name)
    calls = 0
    for item in raw:
        if not isinstance(item, dict) or item.get("role") not in {"system", "user", "assistant", "tool"}:
            raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "Each message needs a 'role' of system, user, assistant or tool.")
        if item.get("images"):
            raise _refuse(501, "ERROR_MODEL_API_IMAGES_NOT_SUPPORTED", "Mucaro's model API does not accept images yet.")
        content = item.get("content")
        if content is not None and not isinstance(content, str):
            raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "A message's 'content' must be text.")
        role = item["role"]
        message: dict[str, Any] = {"role": role, "content": content or ""}
        if role == "assistant" and item.get("tool_calls"):
            if not isinstance(item["tool_calls"], list):
                raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'tool_calls' must be a list.")
            converted = []
            for call in item["tool_calls"]:
                function = call.get("function") if isinstance(call, dict) else None
                if not isinstance(function, dict) or not isinstance(function.get("name"), str):
                    raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "Each tool call needs a 'function' with a 'name'.")
                calls += 1
                call_id = f"call_{calls}"
                arguments = function.get("arguments")
                converted.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": function["name"], "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments or {})},
                    }
                )
                waiting.append((call_id, function["name"]))
            message["tool_calls"] = converted
            message["content"] = content or None
        elif role == "tool":
            named = item.get("tool_name") or item.get("name")
            match = next((entry for entry in waiting if entry[1] == named), waiting[0] if waiting else None)
            if match is not None:
                waiting.remove(match)
                message["tool_call_id"] = match[0]
            else:
                calls += 1
                message["tool_call_id"] = f"call_{calls}"
        messages.append(message)
    return messages


def _chat_request(ref: str, payload: dict[str, Any], messages: list[dict[str, Any]], stream: bool) -> dict[str, Any]:
    body: dict[str, Any] = {"model": ref, "messages": messages, "stream": stream, **_sampling(payload)}
    if stream:
        body["stream_options"] = {"include_usage": True}
    tools = payload.get("tools")
    if tools:
        if not isinstance(tools, list):
            raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'tools' must be a list.")
        body["tools"] = tools
    return body


# -- the engine's reply, rewritten into Ollama's format --------------------------------------------------------


def _tool_calls_out(calls: Any) -> list[dict[str, Any]]:
    converted = []
    for call in calls if isinstance(calls, list) else []:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or not function.get("name"):
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                arguments = {}
        converted.append({"function": {"name": function["name"], "arguments": arguments if isinstance(arguments, dict) else {}}})
    return converted


def _milliseconds(value: Any) -> int | None:
    return int(float(value) * 1_000_000) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _closing(started_ns: int, finish: Any, usage: Any, timings: Any) -> dict[str, Any]:
    """The fields of the last object: why it ended, token counts, and times in nanoseconds."""
    usage = usage if isinstance(usage, dict) else {}
    timings = timings if isinstance(timings, dict) else {}
    fields: dict[str, Any] = {
        "done": True,
        "done_reason": "length" if finish == "length" else "stop",
        "total_duration": max(0, time.monotonic_ns() - started_ns),
        "load_duration": 0,
        "prompt_eval_count": int(usage.get("prompt_tokens") or timings.get("prompt_n") or 0),
        "eval_count": int(usage.get("completion_tokens") or timings.get("predicted_n") or 0),
    }
    for name, source in (("prompt_eval_duration", "prompt_ms"), ("eval_duration", "predicted_ms")):
        duration = _milliseconds(timings.get(source))
        if duration is not None:
            fields[name] = duration
    return fields


def _shape(kind: str, ref: str, text: str = "", **message_fields: Any) -> dict[str, Any]:
    head = {"model": ref, "created_at": _now()}
    if kind == "chat":
        return {**head, "message": {"role": "assistant", "content": text, **message_fields}}
    extra = {"thinking": message_fields["thinking"]} if message_fields.get("thinking") else {}
    return {**head, "response": text, **extra}


def _engine_json(status: int, reply: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(reply)
    except ValueError:
        parsed = None
    if status >= 400 or not isinstance(parsed, dict):
        error = parsed.get("error") if isinstance(parsed, dict) else None
        detail = error.get("message") if isinstance(error, dict) else error if isinstance(error, str) else None
        raise core.ModelApiError(
            status if status >= 400 else 502, "ERROR_ENGINE_REFUSED_REQUEST", str(detail or "The model engine refused the request."), kind="server_error"
        )
    return parsed


def _whole(kind: str, ref: str, parsed: dict[str, Any], started_ns: int) -> dict[str, Any]:
    choices = parsed.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    closing = _closing(started_ns, choice.get("finish_reason"), parsed.get("usage"), parsed.get("timings"))
    if kind == "raw":
        return {**_shape("generate", ref, str(choice.get("text") or "")), **closing}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    fields: dict[str, Any] = {}
    if message.get("reasoning_content"):
        fields["thinking"] = str(message["reasoning_content"])
    calls = _tool_calls_out(message.get("tool_calls")) if kind == "chat" else []
    if calls:
        fields["tool_calls"] = calls
    return {**_shape(kind, ref, str(message.get("content") or ""), **fields), **closing}


def _line(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8") + b"\n"


class _Lines:
    """Turns the engine's event stream into Ollama's lines of JSON, one object per piece and a last one with totals."""

    content_type = NDJSON

    def __init__(self, kind: str, ref: str, started_ns: int) -> None:
        self.kind = kind
        self.ref = ref
        self.started_ns = started_ns
        self._buffer = b""
        self._calls: dict[int, dict[str, str]] = {}
        self._finish: Any = None
        self._usage: Any = None
        self._timings: Any = None
        self._errored = False

    def _event(self, event: dict[str, Any]) -> bytes:
        if event.get("error"):
            error = event["error"]
            self._errored = True
            return self.failure("ERROR_ENGINE_REFUSED_REQUEST", str(error.get("message") if isinstance(error, dict) else error))
        if isinstance(event.get("usage"), dict):
            self._usage = event["usage"]
        if isinstance(event.get("timings"), dict):
            self._timings = event["timings"]
        choices = event.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        if choice is None:
            return b""
        if choice.get("finish_reason"):
            self._finish = choice["finish_reason"]
        kind = "generate" if self.kind == "raw" else self.kind
        if self.kind == "raw":
            return _line({**_shape(kind, self.ref, choice["text"]), "done": False}) if choice.get("text") else b""
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        for call in delta.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            kept = self._calls.setdefault(int(call.get("index") or 0), {"name": "", "arguments": ""})
            kept["name"] += str(function.get("name") or "")
            kept["arguments"] += str(function.get("arguments") or "")
        out = b""
        if delta.get("reasoning_content"):
            out += _line({**_shape(kind, self.ref, "", thinking=str(delta["reasoning_content"])), "done": False})
        if delta.get("content"):
            out += _line({**_shape(kind, self.ref, str(delta["content"])), "done": False})
        return out

    def feed(self, chunk: bytes) -> bytes:
        self._buffer += chunk
        out = b""
        while b"\n" in self._buffer and not self._errored:
            raw, self._buffer = self._buffer.split(b"\n", 1)
            raw = raw.strip()
            if not raw.startswith(b"data:") or raw[5:].strip() == b"[DONE]":
                continue
            try:
                event = json.loads(raw[5:])
            except ValueError:
                continue
            if isinstance(event, dict):
                out += self._event(event)
        return out

    def finish(self) -> bytes:
        if self._errored:
            return b""
        kind = "generate" if self.kind == "raw" else self.kind
        out = b""
        calls = [{"function": {"name": call["name"], "arguments": call["arguments"]}} for _, call in sorted(self._calls.items())]
        calls = _tool_calls_out(calls) if self.kind == "chat" else []
        if calls:
            out += _line({**_shape(kind, self.ref, "", tool_calls=calls), "done": False})
        return out + _line({**_shape(kind, self.ref, ""), **_closing(self.started_ns, self._finish, self._usage, self._timings)})

    def failure(self, status: str, detail: str) -> bytes:
        self._errored = True
        return _line({"error": detail, "mucaro_status": status})


# -- the routes -----------------------------------------------------------------------------------------


def _unload_now(payload: dict[str, Any]) -> bool:
    value = payload.get("keep_alive")
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value == 0
    return isinstance(value, str) and value.strip().rstrip("smh") in {"0", "0.0"}


def _load_only(kind: str, ref: str, payload: dict[str, Any], started_ns: int, cfg: Settings) -> dict[str, Any]:
    """A request with nothing to answer is Ollama's way to load a model, or with ``keep_alive: 0`` to unload it."""
    core._require_model_permission(cfg)
    reason = "load"
    try:
        if _unload_now(payload):
            reason = "unload"
            if _in_use(ref, cfg)[0]:
                model_scheduler.SCHEDULER.unload(ref, cfg)
        else:
            model_scheduler.SCHEDULER.load(ref, cfg)
    except EngineError as exc:
        raise core._engine_refusal(exc) from exc
    return {**_shape(kind, ref, ""), "done": True, "done_reason": reason, "total_duration": max(0, time.monotonic_ns() - started_ns), "load_duration": 0}


def register(app: FastAPI, cfg: Settings) -> None:
    def actor(request: Request) -> str:
        return f"model_api:{getattr(request.state, 'model_api_key_id', 'unknown')}"

    async def answer(kind: str, ref: str, path: str, body: dict[str, Any], stream: bool, started_ns: int) -> Response:
        opened = await asyncio.to_thread(core._open_upstream, ref, path, json.dumps(body).encode("utf-8"), cfg)
        if isinstance(opened, core._Upstream):
            return core._StreamRelay(opened, _Lines(kind, ref, started_ns))
        status, _content_type, reply = opened
        whole = _whole(kind, ref, _engine_json(status, reply), started_ns)
        if not stream:
            return JSONResponse(whole)
        # The engine answered in one piece although a stream was asked for; the caller still gets lines.
        closing = {key: whole.pop(key) for key in list(whole) if key not in {"model", "created_at", "message", "response", "thinking"}}
        final_kind = "generate" if kind == "raw" else kind
        return Response(content=_line({**whole, "done": False}) + _line({**_shape(final_kind, ref, ""), **closing}), media_type=NDJSON)

    @app.get("/api/version")
    def version() -> dict[str, str]:
        return {"version": _version()}

    @app.get("/api/tags")
    def tags() -> dict[str, Any]:
        return {"models": _tags(cfg)}

    @app.get("/api/ps")
    def ps() -> dict[str, Any]:
        return {"models": _ps(cfg)}

    @app.post("/api/show")
    async def show(request: Request) -> dict[str, Any]:
        return await asyncio.to_thread(_show, await _json_body(request), cfg)

    @app.post("/api/chat")
    async def chat(request: Request) -> Response:
        started_ns = time.monotonic_ns()
        payload = await _json_body(request)
        ref = await asyncio.to_thread(core._resolve, payload, "text.generate", cfg)
        messages = _messages(payload.get("messages") or [])
        if not messages:
            return JSONResponse(await asyncio.to_thread(_load_only, "chat", ref, payload, started_ns, cfg))
        stream = payload.get("stream") is not False
        return await answer("chat", ref, "/chat/completions", _chat_request(ref, payload, messages, stream), stream, started_ns)

    @app.post("/api/generate")
    async def generate(request: Request) -> Response:
        started_ns = time.monotonic_ns()
        payload = await _json_body(request)
        ref = await asyncio.to_thread(core._resolve, payload, "text.generate", cfg)
        if payload.get("images"):
            raise _refuse(501, "ERROR_MODEL_API_IMAGES_NOT_SUPPORTED", "Mucaro's model API does not accept images yet.")
        if payload.get("suffix"):
            raise _refuse(501, "ERROR_MODEL_API_SUFFIX_NOT_SUPPORTED", "Mucaro's model API does not support 'suffix'.")
        prompt, system = payload.get("prompt") or "", payload.get("system") or ""
        if not isinstance(prompt, str) or not isinstance(system, str):
            raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'prompt' and 'system' must be text.")
        if not prompt:
            return JSONResponse(await asyncio.to_thread(_load_only, "generate", ref, payload, started_ns, cfg))
        stream = payload.get("stream") is not False
        if payload.get("raw") is True:
            body = {"model": ref, "prompt": prompt, "stream": stream, **_sampling(payload)}
            return await answer("raw", ref, "/completions", body, stream, started_ns)
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        return await answer("generate", ref, "/chat/completions", _chat_request(ref, {**payload, "tools": None}, messages, stream), stream, started_ns)

    @app.post("/api/embed")
    async def embed(request: Request) -> Response:
        started_ns = time.monotonic_ns()
        payload = await _json_body(request)
        ref = await asyncio.to_thread(core._resolve, payload, "embedding.generate", cfg)
        texts = payload.get("input")
        texts = [texts] if isinstance(texts, str) else texts
        if not isinstance(texts, list) or not texts or not all(isinstance(text, str) for text in texts):
            raise _refuse(400, "ERROR_MODEL_API_BODY_INVALID", "'input' must be text or a list of texts.")
        opened = await asyncio.to_thread(core._open_upstream, ref, "/embeddings", json.dumps({"model": ref, "input": texts}).encode("utf-8"), cfg)
        if isinstance(opened, core._Upstream):
            await asyncio.to_thread(opened.close)
            raise core.ModelApiError(502, "ERROR_ENGINE_REFUSED_REQUEST", "The model engine answered embeddings with a stream.", kind="server_error")
        parsed = _engine_json(opened[0], opened[2])
        rows = sorted((row for row in parsed.get("data") or [] if isinstance(row, dict)), key=lambda row: int(row.get("index") or 0))
        usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
        return JSONResponse(
            {
                "model": ref,
                "embeddings": [row.get("embedding") for row in rows],
                "total_duration": max(0, time.monotonic_ns() - started_ns),
                "load_duration": 0,
                "prompt_eval_count": int(usage.get("prompt_tokens") or 0),
            }
        )

    @app.post("/api/copy")
    async def copy(request: Request) -> dict[str, str]:
        await asyncio.to_thread(_copy, await _json_body(request), actor(request), cfg)
        return {"status": "success"}

    @app.delete("/api/delete")
    async def delete(request: Request) -> dict[str, str]:
        await asyncio.to_thread(_delete, await _json_body(request), actor(request), cfg)
        return {"status": "success"}

    def not_here(path: str) -> Any:
        async def refuse_it() -> None:
            raise _refuse(501, *NOT_HERE[path])

        return refuse_it

    for path in NOT_HERE:
        app.post(path)(not_here(path))
