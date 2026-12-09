"""Voice input: send one recording to the operator's speech-to-text server and return the text.

The server is any OpenAI-compatible ``/audio/transcriptions`` endpoint (a local Whisper server, for example),
configured in the ``speech`` section of the model settings. A server on this computer is used freely. Any other
server receives recordings only when the operator has allowed it (``allow_remote``) and live mode is on, the same
two gates a remote chat model has.

Recordings are not stored: the bytes go to the server and are dropped. The text comes back to the person's
composer for review and is never sent as a message by this module.
"""

from __future__ import annotations

import json
import os
import secrets
import urllib.error
import urllib.request
from typing import Any

from .config import Settings, settings
from .model_settings import speech_settings
from .permission_engine import PermissionEngineError, PermissionRequest, require as require_permission

MAX_AUDIO_BYTES = 25 * 1024 * 1024  # the OpenAI transcription limit; local servers accept at least this
MAX_RESPONSE_BYTES = 1_000_000
MAX_TEXT_CHARS = 20_000
TIMEOUT_SECONDS = 120.0
MAX_LANGUAGE_CHARS = 12

# Media types the browser's recorder produces, with the file extension the server expects for each.
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "mp4",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/mpeg": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
}


class TranscriptionError(Exception):
    def __init__(self, status: str, detail: str, http_status: int = 400) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.http_status = http_status


def _media_type(content_type: str | None) -> str:
    return str(content_type or "").split(";", 1)[0].strip().lower()


def _looks_like_audio(data: bytes, media_type: str) -> bool:
    """A light check that the bytes are the container the browser said they are."""
    head = data[:16]
    if media_type == "audio/webm":
        return head.startswith(b"\x1a\x45\xdf\xa3")
    if media_type == "audio/ogg":
        return head.startswith(b"OggS")
    if media_type in {"audio/mp4", "audio/x-m4a", "audio/m4a"}:
        return head[4:8] == b"ftyp"
    if media_type == "audio/mpeg":
        return head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if media_type in {"audio/wav", "audio/x-wav", "audio/wave"}:
        return head.startswith(b"RIFF") and head[8:12] == b"WAVE"
    return False


def speech_status(cfg: Settings = settings) -> dict[str, Any]:
    """Whether voice input can be used now, and if not, why (for the composer's microphone button)."""
    speech = speech_settings(cfg)
    reason = None
    if not speech["base_url"]:
        reason = "SPEECH_SERVER_NOT_SET"
    elif speech["locality"] == "remote" and not speech["allow_remote"]:
        reason = "SPEECH_REMOTE_NOT_ALLOWED"
    elif speech["locality"] == "remote" and os.getenv("MUCARO_AI_LIVE_MODE") != "1":
        reason = "LIVE_MODE_DISABLED"
    return {"ready": reason is None, "reason": reason, "locality": speech["locality"], "max_audio_bytes": MAX_AUDIO_BYTES}


def _multipart(fields: dict[str, str], file_field: str, filename: str, media_type: str, data: bytes) -> tuple[bytes, str]:
    boundary = f"mucaro-{secrets.token_hex(16)}"
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {media_type}\r\n\r\n".encode("utf-8")
    )
    parts.append(data)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _clean_language(language: str | None) -> str | None:
    value = str(language or "").strip().lower()
    if not value:
        return None
    if len(value) > MAX_LANGUAGE_CHARS or not all(ch.isalpha() or ch == "-" for ch in value):
        raise TranscriptionError("ERROR_TRANSCRIBE_LANGUAGE_INVALID", "Language must be a code such as en or es.")
    return value


def transcribe(data: bytes, content_type: str | None, *, language: str | None = None, cfg: Settings = settings) -> dict[str, Any]:
    """Send one recording to the configured speech server and return {"text", "locality", "model"}."""
    media_type = _media_type(content_type)
    if media_type not in AUDIO_TYPES:
        raise TranscriptionError("ERROR_TRANSCRIBE_AUDIO_TYPE", f"Unsupported audio type: {media_type or 'none'}.", 415)
    if not data:
        raise TranscriptionError("ERROR_TRANSCRIBE_AUDIO_EMPTY", "The recording is empty.")
    if len(data) > MAX_AUDIO_BYTES:
        raise TranscriptionError("ERROR_TRANSCRIBE_AUDIO_TOO_LARGE", f"Recordings are limited to {MAX_AUDIO_BYTES} bytes.", 413)
    if not _looks_like_audio(data, media_type):
        raise TranscriptionError("ERROR_TRANSCRIBE_AUDIO_TYPE", f"The recording is not {media_type} audio.", 415)
    lang = _clean_language(language)

    speech = speech_settings(cfg)
    status = speech_status(cfg)
    if status["reason"] == "SPEECH_SERVER_NOT_SET":
        raise TranscriptionError("ERROR_SPEECH_SERVER_NOT_SET", "Set a speech-to-text server in Settings first.", 409)
    if status["reason"] == "SPEECH_REMOTE_NOT_ALLOWED":
        raise TranscriptionError(
            "ERROR_SPEECH_REMOTE_NOT_ALLOWED",
            "This speech server is not on this computer; allow sending recordings to it in Settings first.",
            403,
        )
    if status["reason"] == "LIVE_MODE_DISABLED":
        raise TranscriptionError("ERROR_LIVE_MODE_DISABLED", "Set MUCARO_AI_LIVE_MODE=1 to send recordings to a server on the network.", 403)

    # A speech server is a model: the call goes through the same permission check as every model invocation.
    try:
        require_permission(
            PermissionRequest(
                capability="model.invoke",
                subject="transcription.transcribe",
                target=f"speech:{speech['locality']}",
                origin="operator",
            ),
            cfg=cfg,
        )
    except PermissionEngineError as exc:
        raise TranscriptionError(exc.status, exc.detail, 403) from exc

    fields = {"model": speech["model"], "response_format": "json"}
    if lang:
        fields["language"] = lang
    body, multipart_type = _multipart(fields, "file", f"recording.{AUDIO_TYPES[media_type]}", media_type, data)
    headers = {"Content-Type": multipart_type, "Accept": "application/json"}
    if speech["api_key"]:
        headers["Authorization"] = f"Bearer {speech['api_key']}"
    request = urllib.request.Request(f"{speech['base_url']}/audio/transcriptions", data=body, headers=headers, method="POST")
    # Loopback traffic never goes through an environment proxy; a network server is reached like any other host.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if speech["locality"] == "local" else urllib.request.build_opener()
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            reply_type = _media_type(response.headers.get("Content-Type"))
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            raise TranscriptionError("ERROR_SPEECH_SERVER_REJECTED_KEY", "The speech server rejected the API key.", 502) from exc
        raise TranscriptionError("ERROR_SPEECH_SERVER_FAILED", f"The speech server answered HTTP {exc.code}.", 502) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise TranscriptionError("ERROR_SPEECH_SERVER_UNREACHABLE", f"No speech server is answering at {speech['base_url']}.", 502) from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise TranscriptionError("ERROR_SPEECH_RESPONSE_INVALID", "The speech server's reply is too large.", 502)
    text_reply = raw.decode("utf-8", errors="replace")
    if reply_type == "application/json" or text_reply.lstrip().startswith("{"):
        try:
            payload = json.loads(text_reply)
        except ValueError as exc:
            raise TranscriptionError("ERROR_SPEECH_RESPONSE_INVALID", "The speech server's reply is not valid JSON.", 502) from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            raise TranscriptionError("ERROR_SPEECH_RESPONSE_INVALID", "The speech server's reply has no text.", 502)
    else:
        text = text_reply
    text = "".join(ch for ch in text if ch in "\n\t" or ord(ch) >= 32).strip()
    return {"text": text[:MAX_TEXT_CHARS], "truncated": len(text) > MAX_TEXT_CHARS, "locality": speech["locality"], "model": speech["model"]}
