"""The "Automatic, local only" model choice never reaches a remote provider.

The options are the ones frontend/src/autoLocalModel.js sends (see frontend/tests/autoLocalModel.test.mjs). Every
remote provider is made ready here, with a key and a server, so only the routing rules keep content on the device.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import backend.app.model_routing_policy as routing
from backend.app import services
from backend.app.config import Settings
from backend.app.model_failover import FailoverPolicy
from backend.app.model_router import ModelProviderError, list_model_providers

AUTO_LOCAL = {"model_provider": "builtin_engine", "model_name": None, "allow_live": False, "allow_mock_fallback": False}
CHUNKS = [{"chunk_id": "c1", "source_id": "s1", "text": "private text", "score": 1.0}]


@pytest.fixture()
def cfg(tmp_path: Path) -> Settings:
    data = tmp_path / "data"
    return Settings(
        project_root=tmp_path,
        data_dir=data,
        input_dir=data / "input",
        processed_dir=data / "processed",
        export_dir=data / "exports",
        index_dir=data / "indexes",
        sqlite_path=data / "processed" / "test.sqlite3",
        default_model_provider="mock",
        default_model_name="mock",
    )


def _ask(cfg: Settings, monkeypatch: pytest.MonkeyPatch, *, engine_ready: bool, **options: Any) -> tuple[dict[str, Any], list[str]]:
    """Ask with every provider ready (the engine as told) and every model failing; returns the result and who was called."""
    real = list_model_providers(cfg)

    def ready(_cfg: Settings, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {**row, "status": "MODEL_PROVIDER_READY" if engine_ready or row["name"] != "builtin_engine" else "MODEL_PROVIDER_NOT_READY"}
            for row in real
        ]

    called: list[str] = []

    def failing(*_args: Any, model_provider: str, **_kwargs: Any) -> dict[str, Any]:
        called.append(model_provider)
        raise ModelProviderError("ERROR_MODEL_PROVIDER_UNAVAILABLE", f"{model_provider} is down")

    monkeypatch.setattr(routing, "list_model_providers", ready)
    monkeypatch.setattr(services, "get_chunks", lambda _cfg: CHUNKS)
    monkeypatch.setattr(services, "retrieve", lambda *_a, **_k: {"status": "RETRIEVAL_OK", "retrieved_chunks": CHUNKS})
    monkeypatch.setattr(services, "generate_answer", failing)
    policy = FailoverPolicy(max_attempts_per_provider=1, backoff_seconds=())
    return services.answer_question("q", cfg=cfg, persist=False, failover_policy=policy, **{**AUTO_LOCAL, **options}), called


def _remote(cfg: Settings) -> set[str]:
    return {row["name"] for row in list_model_providers(cfg) if row["locality"] == "remote"}


def test_every_remote_provider_needs_the_consent_this_choice_withholds(cfg: Settings) -> None:
    rows = list_model_providers(cfg)
    assert _remote(cfg) == {"anthropic", "openai_compatible_remote"}
    assert all(row["live"] for row in rows if row["locality"] == "remote")


def test_when_the_engine_is_not_ready_the_message_fails_and_no_model_is_called(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    result, called = _ask(cfg, monkeypatch, engine_ready=False)
    assert result["status"] == "ERROR_MODEL_ROUTE_BLOCKED"
    assert "answer" not in result
    assert called == []


def test_when_the_engine_fails_only_models_on_this_device_are_tried(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    result, called = _ask(cfg, monkeypatch, engine_ready=True)
    assert "answer" not in result
    assert called[0] == "builtin_engine"
    assert not set(called) & _remote(cfg)
    assert "mock" not in called  # nor is quoted source text passed off as the reply


def test_control_the_same_failure_does_reach_a_remote_provider_with_consent(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    _result, called = _ask(cfg, monkeypatch, engine_ready=True, allow_live=True)
    assert set(called) & _remote(cfg), "without allow_live off, this setup would send content to a remote model"
