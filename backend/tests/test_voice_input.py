"""Voice input: a recording goes to the operator's speech-to-text server and only the text comes back."""

from __future__ import annotations

import json
import stat
import threading
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from backend.app import model_settings, transcription
from backend.app.error_categories import classify_error
from backend.app.governance_audit import load_governance_events
from backend.app.main import create_app
from backend.app.model_settings import public_model_settings, save_model_settings, speech_settings
from backend.app.transcription import TranscriptionError, speech_status, transcribe
from backend.tests.test_api import make_settings

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 60  # the EBML magic a browser recording starts with
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
SPEECH_KEY = "sk-speech-test-key"


class _Whisper(BaseHTTPRequestHandler):
    """An OpenAI-compatible /audio/transcriptions endpoint that records what it was sent."""

    received: list[dict] = []
    status = 200
    reply: bytes = json.dumps({"text": "  Hola, what is source lineage?  "}).encode()
    reply_type = "application/json"

    def log_message(self, *args):
        return

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        message = BytesParser(policy=email_policy).parsebytes(
            f"Content-Type: {self.headers.get('Content-Type')}\r\n\r\n".encode() + body
        )
        fields, files = {}, {}
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            if part.get_filename():
                files[name] = {"filename": part.get_filename(), "type": part.get_content_type(), "bytes": part.get_payload(decode=True)}
            else:
                fields[name] = part.get_content()
        type(self).received.append({"path": self.path, "auth": self.headers.get("Authorization"), "fields": fields, "files": files})
        self.send_response(type(self).status)
        self.send_header("Content-Type", type(self).reply_type)
        self.send_header("Content-Length", str(len(type(self).reply)))
        self.end_headers()
        self.wfile.write(type(self).reply)


@pytest.fixture()
def whisper(monkeypatch):
    _Whisper.received = []
    _Whisper.status = 200
    _Whisper.reply = json.dumps({"text": "  Hola, what is source lineage?  "}).encode()
    _Whisper.reply_type = "application/json"
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Whisper)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    for name in ("MUCARO_AI_SPEECH_URL", "MUCARO_AI_SPEECH_MODEL", "MUCARO_AI_SPEECH_API_KEY", "MUCARO_AI_LIVE_MODE",
                 "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    yield f"http://127.0.0.1:{httpd.server_address[1]}/v1"
    httpd.shutdown()


@pytest.fixture()
def cfg(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    return settings


def test_speech_settings_are_saved_with_a_write_only_key_and_audited(cfg, whisper):
    assert speech_settings(cfg)["base_url"] == ""
    saved = save_model_settings({"speech": {"base_url": whisper, "model": "small.en", "api_key": SPEECH_KEY}}, cfg)
    assert saved["speech"] == {"base_url": whisper, "model": "small.en", "api_key_configured": True, "allow_remote": False, "locality": "local"}
    assert SPEECH_KEY not in json.dumps(saved)
    path = cfg.processed_dir / model_settings.SETTINGS_FILENAME
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    events = [event for event in load_governance_events(cfg) if event["event"] == "MODEL_SETTINGS_CHANGED"]
    changes = events[-1]["details"]["changes"]
    assert {"section": "speech", "field": "credential", "change": "SET"} in changes
    assert SPEECH_KEY not in json.dumps(events)
    # Omitted fields are kept; consent is recorded and audited on its own.
    save_model_settings({"speech": {"allow_remote": True}}, cfg)
    assert speech_settings(cfg)["api_key"] == SPEECH_KEY and speech_settings(cfg)["allow_remote"] is True
    last = [event for event in load_governance_events(cfg) if event["event"] == "MODEL_SETTINGS_CHANGED"][-1]
    assert {"section": "speech", "field": "allow_remote", "from": False, "to": True} in last["details"]["changes"]
    # The default model stands in for a server that ignores the name.
    save_model_settings({"speech": {"model": ""}}, cfg)
    assert speech_settings(cfg)["model"] == model_settings.DEFAULT_SPEECH_MODEL


def test_a_local_recording_is_transcribed_and_only_the_text_comes_back(cfg, whisper):
    save_model_settings({"speech": {"base_url": whisper, "model": "small.en", "api_key": SPEECH_KEY}}, cfg)
    result = transcribe(WEBM, "audio/webm;codecs=opus", language="es", cfg=cfg)
    assert result == {"text": "Hola, what is source lineage?", "truncated": False, "locality": "local", "model": "small.en"}
    sent = _Whisper.received[-1]
    assert sent["path"] == "/v1/audio/transcriptions"
    assert sent["auth"] == f"Bearer {SPEECH_KEY}"
    assert sent["fields"] == {"model": "small.en", "response_format": "json", "language": "es"}
    assert sent["files"]["file"] == {"filename": "recording.webm", "type": "audio/webm", "bytes": WEBM}
    # No copy of the recording is kept by Mucaro.
    assert not any(WEBM in path.read_bytes() for path in cfg.data_dir.rglob("*") if path.is_file())


def test_a_plain_text_reply_is_accepted_and_control_characters_are_dropped(cfg, whisper):
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    _Whisper.reply, _Whisper.reply_type = b"line one\x07\nline two\x1b", "text/plain"
    assert transcribe(WAV, "audio/wav", cfg=cfg)["text"] == "line one\nline two"
    assert _Whisper.received[-1]["auth"] is None


@pytest.mark.parametrize(
    ("data", "content_type", "status"),
    [
        (WEBM, "video/webm", "ERROR_TRANSCRIBE_AUDIO_TYPE"),
        (b"#!/bin/sh\necho not audio", "audio/webm", "ERROR_TRANSCRIBE_AUDIO_TYPE"),
        (WAV, "audio/webm", "ERROR_TRANSCRIBE_AUDIO_TYPE"),
        (b"", "audio/webm", "ERROR_TRANSCRIBE_AUDIO_EMPTY"),
    ],
)
def test_only_real_audio_is_forwarded(cfg, whisper, data, content_type, status):
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    with pytest.raises(TranscriptionError) as caught:
        transcribe(data, content_type, cfg=cfg)
    assert caught.value.status == status
    assert _Whisper.received == []


def test_a_bad_language_code_is_refused_before_sending(cfg, whisper):
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", language='en"\r\nX: y', cfg=cfg)
    assert caught.value.status == "ERROR_TRANSCRIBE_LANGUAGE_INVALID"
    assert _Whisper.received == []


def test_without_a_speech_server_voice_input_says_what_to_set(cfg, whisper):
    assert speech_status(cfg) == {"ready": False, "reason": "SPEECH_SERVER_NOT_SET", "locality": None, "max_audio_bytes": transcription.MAX_AUDIO_BYTES}
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert (caught.value.status, caught.value.http_status) == ("ERROR_SPEECH_SERVER_NOT_SET", 409)
    assert classify_error("ERROR_SPEECH_SERVER_NOT_SET") == "INPUT_INVALID"


def test_a_server_on_the_network_needs_consent_and_live_mode(cfg, whisper, monkeypatch):
    # The fake server is on loopback, so treat its address as a network host for this test.
    monkeypatch.setattr(model_settings, "is_loopback_url", lambda url: False)
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    assert speech_settings(cfg)["locality"] == "remote"
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert (caught.value.status, caught.value.http_status) == ("ERROR_SPEECH_REMOTE_NOT_ALLOWED", 403)
    assert classify_error(caught.value.status) == "BLOCKED_ACTION"
    save_model_settings({"speech": {"allow_remote": True}}, cfg)
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert caught.value.status == "ERROR_LIVE_MODE_DISABLED"
    assert _Whisper.received == []
    monkeypatch.setenv("MUCARO_AI_LIVE_MODE", "1")
    assert speech_status(cfg)["ready"] is True
    assert transcribe(WEBM, "audio/webm", cfg=cfg)["locality"] == "remote"
    assert len(_Whisper.received) == 1


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, "ERROR_SPEECH_SERVER_REJECTED_KEY"), (500, "ERROR_SPEECH_SERVER_FAILED")],
)
def test_server_failures_are_reported_plainly(cfg, whisper, status, error):
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    _Whisper.status = status
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert caught.value.status == error
    assert classify_error(error) == "REMOTE_SERVICE_UNAVAILABLE"


def test_an_unreachable_server_and_a_reply_without_text(cfg, whisper):
    save_model_settings({"speech": {"base_url": "http://127.0.0.1:9/v1"}}, cfg)
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert caught.value.status == "ERROR_SPEECH_SERVER_UNREACHABLE"
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    _Whisper.reply = json.dumps({"segments": []}).encode()
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert caught.value.status == "ERROR_SPEECH_RESPONSE_INVALID"


def test_the_api_transcribes_an_upload_and_reports_status(cfg, whisper):
    client = TestClient(create_app(cfg))
    assert client.get("/speech").json()["reason"] == "SPEECH_SERVER_NOT_SET"
    refused = client.post("/transcribe", files={"audio": ("clip.webm", WEBM, "audio/webm")})
    assert refused.status_code == 409
    assert refused.json()["detail"]["status"] == "ERROR_SPEECH_SERVER_NOT_SET"
    saved = client.put("/models/settings", json={"speech": {"base_url": whisper, "api_key": SPEECH_KEY}})
    assert saved.status_code == 200
    assert saved.json()["settings"]["speech"]["api_key_configured"] is True
    assert SPEECH_KEY not in saved.text and SPEECH_KEY not in client.get("/models").text
    assert client.get("/speech").json()["ready"] is True
    done = client.post("/transcribe", files={"audio": ("clip.webm", WEBM, "audio/webm")}, data={"language": "en"})
    assert done.status_code == 200
    assert done.json()["status"] == "TRANSCRIBED"
    assert done.json()["text"] == "Hola, what is source lineage?"
    wrong = client.post("/transcribe", files={"audio": ("clip.png", b"\x89PNG\r\n\x1a\n", "image/png")})
    assert wrong.status_code == 415
    assert wrong.json()["detail"]["category"] == "UNSUPPORTED_FORMAT"


def test_the_api_refuses_a_recording_over_the_limit(cfg, whisper, monkeypatch):
    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    monkeypatch.setattr("backend.app.main.MAX_AUDIO_BYTES", 128)
    client = TestClient(create_app(cfg))
    response = client.post("/transcribe", files={"audio": ("clip.webm", WEBM + b"\x00" * 200, "audio/webm")})
    assert response.status_code == 400
    assert response.json()["detail"]["status"] == "ERROR_UPLOAD_TOO_LARGE"
    assert _Whisper.received == []


def test_transcribing_needs_the_operator_token_when_one_is_set(tmp_path, whisper):
    settings = make_settings(tmp_path, operator_token="op-token")
    settings.ensure_dirs()
    save_model_settings({"speech": {"base_url": whisper}}, settings)
    client = TestClient(create_app(settings))
    assert client.post("/transcribe", files={"audio": ("clip.webm", WEBM, "audio/webm")}).status_code == 401
    assert _Whisper.received == []
    ok = client.post(
        "/transcribe",
        files={"audio": ("clip.webm", WEBM, "audio/webm")},
        headers={"X-Mucaro-Token": "op-token"},
    )
    assert ok.status_code == 200


def test_public_settings_never_carry_any_key(cfg, whisper):
    save_model_settings({"remote": {"api_key": "sk-remote"}, "speech": {"base_url": whisper, "api_key": SPEECH_KEY}}, cfg)
    text = json.dumps(public_model_settings(cfg))
    assert "sk-remote" not in text and SPEECH_KEY not in text



def test_transcription_goes_through_the_permission_engine(cfg, whisper, monkeypatch):
    """The speech call is a model invocation: a permission-engine denial stops it before any byte leaves."""
    from backend.app.permission_engine import DENY, PermissionDecision, PermissionEngineError

    save_model_settings({"speech": {"base_url": whisper}}, cfg)
    seen = []

    def deny(request, *, cfg):
        seen.append((request.capability, request.subject, request.target, request.origin))
        raise PermissionEngineError(PermissionDecision(DENY, request.capability, request.subject, request.target, request.origin, ("blocked for the test",)))

    monkeypatch.setattr(transcription, "require_permission", deny)
    with pytest.raises(TranscriptionError) as caught:
        transcribe(WEBM, "audio/webm", cfg=cfg)
    assert _Whisper.received == []
    assert caught.value.status == "ERROR_PERMISSION_DENIED"
    assert caught.value.http_status == 403
    assert seen == [("model.invoke", "transcription.transcribe", "speech:local", "operator")]
