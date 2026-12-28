from __future__ import annotations

import copy
import json

import pytest

from scripts import shadow_evidence


BASE = "a" * 40
HEAD = "b" * 40
REQUIRED = ["stale", "unexpected_codes"]


def manifest():
    return {
        "schema_version": shadow_evidence.SCHEMA_VERSION,
        "base_sha": BASE,
        "checkpoint_sha": HEAD,
        "vectors": [
            {
                "vector": "stale",
                "state": "PASS",
                "rationale": "Exact stale-input regression.",
                "evidence": [
                    {
                        "evidence_id": "stale-test",
                        "kind": "CHECKPOINT_TEST",
                        "path": "backend/tests/test_example.py",
                        "selector": "test_stale",
                    },
                    {
                        "evidence_id": "stale-execution",
                        "kind": "EXECUTION_RECEIPT",
                        "path": "_architecture/shadow/execution/example.json",
                        "selector": "",
                    },
                ],
            },
            {
                "vector": "unexpected_codes",
                "state": "NOT_APPLICABLE",
                "rationale": "No exit/status-code surface changed.",
                "evidence": [],
            },
        ],
    }


@pytest.fixture(autouse=True)
def fake_checkpoint(monkeypatch):
    monkeypatch.setattr(
        shadow_evidence,
        "_git_show_text",
        lambda checkpoint, path: "def test_stale():\n    pass\n",
    )
    monkeypatch.setattr(shadow_evidence, "_load_execution_receipt", lambda path, checkpoint_sha: None)


def validate(payload):
    return shadow_evidence.validate_manifest(
        payload,
        base_sha=BASE,
        checkpoint_sha=HEAD,
        required_vectors=REQUIRED,
    )


def test_valid_manifest_closes_exact_vector_denominator():
    result = validate(manifest())
    assert set(result) == set(REQUIRED)
    assert result["stale"]["state"] == "PASS"


def test_rejects_stale_base_binding():
    payload = manifest()
    payload["base_sha"] = "c" * 40
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="base_sha mismatch"):
        validate(payload)


def test_rejects_stale_checkpoint_binding():
    payload = manifest()
    payload["checkpoint_sha"] = "c" * 40
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="checkpoint_sha mismatch"):
        validate(payload)


def test_rejects_duplicate_vector_disposition():
    payload = manifest()
    payload["vectors"].append(copy.deepcopy(payload["vectors"][0]))
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="duplicate vector"):
        validate(payload)


def test_rejects_missing_vector():
    payload = manifest()
    payload["vectors"] = payload["vectors"][:1]
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="vector denominator mismatch"):
        validate(payload)


def test_pass_requires_evidence():
    payload = manifest()
    payload["vectors"][0]["evidence"] = []
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="PASS vector requires"):
        validate(payload)



def test_runtime_certification_allows_checkpoint_test_without_preexisting_receipt():
    payload = manifest()
    payload["vectors"][0]["evidence"] = payload["vectors"][0]["evidence"][:1]
    result = shadow_evidence.validate_manifest(
        payload,
        base_sha=BASE,
        checkpoint_sha=HEAD,
        required_vectors=REQUIRED,
        require_execution_receipt=False,
    )
    assert result["stale"]["state"] == "PASS"

def test_pass_requires_exact_checkpoint_execution_receipt():
    payload = manifest()
    payload["vectors"][0]["evidence"] = payload["vectors"][0]["evidence"][:1]
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="execution receipt"):
        validate(payload)


def test_not_applicable_requires_rationale():
    payload = manifest()
    payload["vectors"][1]["rationale"] = ""
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="requires rationale"):
        validate(payload)


def test_not_applicable_cannot_carry_positive_evidence():
    payload = manifest()
    payload["vectors"][1]["evidence"] = [
        {
            "evidence_id": "na-test",
            "kind": "CHECKPOINT_FILE",
            "path": "backend/tests/test_example.py",
            "selector": "",
        }
    ]
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="must not carry"):
        validate(payload)


def test_duplicate_evidence_id_is_rejected_across_vectors():
    payload = manifest()
    payload["vectors"][1]["state"] = "BLOCKED"
    payload["vectors"][1]["evidence"] = [
        {
            "evidence_id": "stale-test",
            "kind": "CHECKPOINT_FILE",
            "path": "backend/tests/test_example.py",
            "selector": "",
        }
    ]
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="duplicate evidence_id"):
        validate(payload)


def test_pass_test_selector_must_exist_at_checkpoint(monkeypatch):
    monkeypatch.setattr(shadow_evidence, "_git_show_text", lambda checkpoint, path: "def other():\n    pass\n")
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="exact test definition"):
        validate(manifest())


def test_checkpoint_file_selector_must_exist_at_checkpoint():
    payload = manifest()
    payload["vectors"][0]["evidence"][0]["kind"] = "CHECKPOINT_FILE"
    payload["vectors"][0]["evidence"][0]["selector"] = "MISSING_SYMBOL"
    with pytest.raises(
        shadow_evidence.ShadowEvidenceError,
        match="selector for stale-test is absent from checkpoint file",
    ):
        validate(payload)


def test_unknown_vector_is_rejected():
    payload = manifest()
    payload["vectors"][1]["vector"] = "made_up"
    with pytest.raises(shadow_evidence.ShadowEvidenceError, match="unknown vector"):
        validate(payload)


def standing():
    return {
        "schema_version": shadow_evidence.STANDING_SCHEMA_VERSION,
        "vectors": [
            {"vector": name, "path": "backend/tests/test_example.py", "test": "test_stale", "rationale": "Example."}
            for name in REQUIRED
        ],
    }


def load_standing(monkeypatch, payload):
    seen = []

    def show(checkpoint, path):
        seen.append(checkpoint)
        return json.dumps(payload) if path == "standing.json" else "def test_stale():\n    pass\n"

    monkeypatch.setattr(shadow_evidence, "_git_show_text", show)
    result = shadow_evidence.load_standing_evidence(
        "standing.json", base_sha=BASE, checkpoint_sha=HEAD, required_vectors=REQUIRED
    )
    assert set(seen) == {HEAD}, "the file and the tests must be read at the exact checkpoint"
    return result


def test_standing_evidence_is_bound_to_the_exact_base_and_checkpoint(monkeypatch):
    bound = shadow_evidence.bind_standing_evidence(standing(), base_sha=BASE, checkpoint_sha=HEAD)
    assert (bound["base_sha"], bound["checkpoint_sha"]) == (BASE, HEAD)
    result = load_standing(monkeypatch, standing())
    assert set(result) == set(REQUIRED)
    assert all(row["evidence"][0]["kind"] == "CHECKPOINT_TEST" for row in result.values())


@pytest.mark.parametrize("break_it", [
    lambda payload: payload["vectors"].pop(),
    lambda payload: payload["vectors"].append(dict(payload["vectors"][0])),
    lambda payload: payload["vectors"][0].update(vector="unknown"),
    lambda payload: payload["vectors"][0].update(test="test_renamed_away"),
    lambda payload: payload["vectors"][0].pop("test"),
    lambda payload: payload.update(schema_version="other"),
    lambda payload: payload.update(vectors=["stale"]),
])
def test_incomplete_or_stale_standing_evidence_fails_closed(monkeypatch, break_it):
    payload = standing()
    break_it(payload)
    with pytest.raises(shadow_evidence.ShadowEvidenceError):
        load_standing(monkeypatch, payload)
