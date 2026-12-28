import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import shadow_qa


def test_adjacent_paths_expands_backend_frontend_schema_and_workflow_surfaces():
    paths = [
        "backend/app/response_flow.py",
        "frontend/src/App.jsx",
        "schemas/answer_trace.schema.json",
        ".github/workflows/ci.yml",
    ]

    adjacent = shadow_qa.adjacent_paths(paths)

    assert "backend/tests" in adjacent
    assert "backend/app/main.py" in adjacent
    assert "backend/app/cli.py" in adjacent
    assert "frontend/src" in adjacent
    assert "scripts" in adjacent
    assert "docs" in adjacent


def test_rendered_frontend_changes_fail_closed_without_browser_evidence():
    state, reason = shadow_qa.classify_rendered(
        ["frontend/src/App.jsx"], checkpoint_sha="a" * 40, receipt_paths=[]
    )

    assert state == "BLOCKED"
    assert "exact-checkpoint browser receipts" in reason


def test_non_frontend_checkpoint_does_not_invent_rendered_pass():
    state, reason = shadow_qa.classify_rendered(
        ["backend/app/response_flow.py"], checkpoint_sha="a" * 40, receipt_paths=[]
    )

    assert state == "AUDIT_ONLY"
    assert "No frontend surface changed" in reason


def test_shadow_bootstrap_vectors_are_explicitly_not_applicable():
    paths = sorted(shadow_qa.SHADOW_BOOTSTRAP_PATHS)

    results = shadow_qa.adversarial_vector_results(paths)

    assert set(results) == set(shadow_qa.REQUIRED_ADVERSARIAL_VECTORS)
    assert all(result["state"] == "NOT_APPLICABLE" for result in results.values())
    assert all("Shadow QA infrastructure" in result["reason"] for result in results.values())


def test_non_bootstrap_runtime_change_cannot_silently_pass_adversarial_vectors():
    results = shadow_qa.adversarial_vector_results(["backend/app/response_flow.py"])

    assert set(results) == set(shadow_qa.REQUIRED_ADVERSARIAL_VECTORS)
    assert all(result["state"] == "UNRESOLVED" for result in results.values())
    assert all("checkpoint-specific adversarial evidence" in result["reason"] for result in results.values())



def test_overall_state_cannot_pass_when_rendered_evidence_is_blocked():
    state = shadow_qa.overall_state_for_results(
        failed_gates=[],
        blocked_gates=[],
        unresolved_vectors=[],
        blocked_vectors=[],
        rendered_state="BLOCKED",
    )

    assert state == "PROVISIONAL"


def test_overall_state_passes_when_all_required_evidence_is_closed():
    state = shadow_qa.overall_state_for_results(
        failed_gates=[],
        blocked_gates=[],
        unresolved_vectors=[],
        blocked_vectors=[],
        rendered_state="AUDIT_ONLY",
    )

    assert state == "PASS"


def test_rendered_receipts_require_exact_checkpoint_both_browsers(tmp_path: Path) -> None:
    checkpoint = "a" * 40
    receipts = []
    for browser in ("chromium 141", "webkit 26"):
        path = tmp_path / f"{browser.split()[0]}.json"
        path.write_text(
            __import__("json").dumps(
                {
                    "schema_version": "mucaro-rendered-qa/1.0",
                    "status": "RENDERED_QA_PASS",
                    "head_sha": checkpoint,
                    "worktree_clean": True,
                    "failed": 0,
                    "browser": browser,
                }
            ),
            encoding="utf-8",
        )
        receipts.append(path)

    state, reason = shadow_qa.classify_rendered(
        ["frontend/src/App.jsx"], checkpoint_sha=checkpoint, receipt_paths=receipts
    )
    assert state == "PASS"
    assert "Chromium and WebKit" in reason


def test_execute_vector_evidence_generates_exact_checkpoint_receipt(monkeypatch) -> None:
    class Completed:
        returncode = 0
        stdout = "1 passed"
        stderr = ""

    monkeypatch.setattr(shadow_qa.subprocess, "run", lambda *args, **kwargs: Completed())
    vectors = {
        "stale": {
            "state": "PASS",
            "evidence": [
                {
                    "kind": "CHECKPOINT_TEST",
                    "path": "backend/tests/test_example.py",
                    "selector": "test_stale",
                }
            ],
        }
    }
    failures = shadow_qa.execute_vector_evidence(vectors, checkpoint_sha="b" * 40)
    assert failures == []
    receipt = vectors["stale"]["runtime_execution_receipt"]
    assert receipt["schema_version"] == "mucaro-shadow-execution-receipt/1.0"
    assert receipt["checkpoint_sha"] == "b" * 40
    assert receipt["status"] == "PASS"

def test_shadow_exit_codes_distinguish_pass_fail_and_provisional():
    assert shadow_qa.exit_code_for_state("PASS") == 0
    assert shadow_qa.exit_code_for_state("FAIL") == 1
    assert shadow_qa.exit_code_for_state("PROVISIONAL") != 0
    assert shadow_qa.exit_code_for_state("BLOCKED") != 0


def test_shadow_workflow_invokes_runner_as_module() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github" / "workflows" / "shadow-qa.yml").read_text(encoding="utf-8")

    assert "python -m scripts.shadow_qa" in workflow
    assert "python scripts/shadow_qa.py" not in workflow

    completed = subprocess.run(
        [sys.executable, "-m", "scripts.shadow_qa", "--help"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "Run bounded MUCARO Shadow QA" in completed.stdout


STANDING = "_architecture/shadow/standing_vector_evidence_v1.json"


def test_repository_standing_evidence_names_one_existing_test_per_required_vector() -> None:
    root = Path(__file__).resolve().parents[2]
    rows = json.loads((root / STANDING).read_text(encoding="utf-8"))["vectors"]
    assert sorted(row["vector"] for row in rows) == sorted(shadow_qa.REQUIRED_ADVERSARIAL_VECTORS)
    for row in rows:
        assert row["rationale"]
        assert f"def {row['test']}(" in (root / row["path"]).read_text(encoding="utf-8"), row


@pytest.mark.parametrize(("returncode", "stdout", "passed"), [
    (0, "...\n3 passed in 0.10s", True),
    (0, "1 passed, 2 warnings in 0.10s", True),
    (0, "s\n1 skipped in 0.10s", False),
    (0, "1 passed, 1 skipped in 0.10s", False),
    (0, "1 xfailed in 0.10s", False),
    (0, "1 xpassed in 0.10s", False),
    (0, "", False),
    (1, "1 failed, 1 passed in 0.10s", False),
    (5, "no tests ran in 0.01s", False),
])
def test_only_a_test_that_really_passed_proves_a_vector(returncode, stdout, passed) -> None:
    assert shadow_qa.vector_tests_passed(returncode, stdout) is passed


def test_standing_evidence_cannot_be_mixed_with_a_manifest_or_replay(monkeypatch) -> None:
    for extra in (["--evidence-manifest", "m.json"], ["--historical-replay"]):
        monkeypatch.setattr(sys, "argv", ["shadow_qa", "--standing-evidence", STANDING, *extra])
        with pytest.raises(SystemExit) as stopped:
            shadow_qa.main()
        assert stopped.value.code == 2


def test_push_runs_gather_the_same_evidence_as_manual_runs() -> None:
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github" / "workflows" / "shadow-qa.yml").read_text(encoding="utf-8")
    steps = {block.splitlines()[0]: block for block in workflow.split("      - name: ")[1:]}
    for name in (
        "Build frontend for rendered QA",
        "Install rendered QA harness and browser engines",
        "Run exact-checkpoint rendered QA (Chromium)",
        "Run exact-checkpoint rendered QA (WebKit)",
    ):
        assert "        if: inputs.historical_replay != true\n" in steps[name]
        assert "github.event_name" not in steps[name]
    # rendered_qa.mjs serves frontend/dist and stops with exit code 2 when it was not built.
    order = list(steps)
    assert "run: npm run build" in steps["Build frontend for rendered QA"]
    assert (
        order.index("Install frontend dependencies")
        < order.index("Build frontend for rendered QA")
        < order.index("Run exact-checkpoint rendered QA (Chromium)")
    )
    assert f"--standing-evidence {STANDING}" in steps["Run bounded Shadow QA"]
    assert "GITHUB_EVENT_NAME" not in steps["Run bounded Shadow QA"]
