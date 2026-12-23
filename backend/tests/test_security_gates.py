"""Negative and positive gates for the security gate detectors (INV-016, MATRIX-014)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from backend.app import security_gates as sg
from scripts import certify_release

ROOT = Path(__file__).resolve().parents[2]


def test_secret_patterns_are_detected_and_clean_text_passes(tmp_path: Path) -> None:
    planted = tmp_path / "leak.txt"
    planted.write_text("key = " + "sk-" + "ant" + "-" + "A" * 30 + "\n", encoding="utf-8")
    clean = tmp_path / "clean.txt"
    clean.write_text("nothing to see\n", encoding="utf-8")
    assert sg.scan_secret_patterns([planted, clean], tmp_path) == ["leak.txt:6"]


def test_evidence_values_under_secret_keys_are_flagged(tmp_path: Path) -> None:
    leaky = tmp_path / "receipt.json"
    leaky.write_text(json.dumps({"run": {"token": "Zx9" * 8}, "rows": [{"password": "correct horse battery"}]}), encoding="utf-8")
    fine = tmp_path / "ok.json"
    fine.write_text(json.dumps({"token_present": True, "api_key_env": "SOME_ENV_NAME", "token": ""}), encoding="utf-8")
    hits = sg.scan_evidence_secret_fields([leaky, fine], tmp_path)
    assert hits == ["receipt.json:token", "receipt.json:password"]


def _finding(rule: str = "S608", path: str = "a.py", code: str = "x") -> dict:
    return {"rule": rule, "path": path, "line": 1, "code": code}


def test_untriaged_high_and_stale_findings_fail_the_triage() -> None:
    dispositions = {
        "rule_dispositions": [{"rule": "S603", "classification": "LOW"}],
        "finding_dispositions": [
            {"rule": "S608", "path": "a.py", "code": "x", "classification": "LOW"},
            {"rule": "S310", "path": "gone.py", "code": "y", "classification": "LOW"},
            {"rule": "S314", "path": "b.py", "code": "z", "classification": "HIGH"},
        ],
    }
    report = sg.triage_findings([_finding(), _finding("S603", "c.py"), _finding("S105", "d.py"), _finding("S314", "b.py", "z")], dispositions)
    assert [row["rule"] for row in report["untriaged"]] == ["S105"]
    assert report["stale_dispositions"] == ["S310:gone.py"]
    assert [row["rule"] for row in report["blocking_high_or_critical"]] == ["S314"]
    assert report["ok"] is False

    clean = sg.triage_findings([_finding(), _finding("S603", "c.py")], {**dispositions, "finding_dispositions": dispositions["finding_dispositions"][:1]})
    assert clean["ok"] is True and not clean["stale_dispositions"]


def test_repository_dispositions_cover_every_current_finding() -> None:
    dispositions = json.loads((ROOT / "_architecture/release/security/static_security_dispositions_v1.json").read_text(encoding="utf-8"))
    findings = sg.static_security_findings(ROOT, ["backend/app", "packaging", "scripts"])
    report = sg.triage_findings(findings, dispositions)
    assert report["untriaged"] == [] and report["stale_dispositions"] == [] and report["ok"]
    assert sg.shell_true_uses(ROOT, ["backend/app", "packaging", "scripts"]) == []


EXCEPTION = {"id": "CVE-1", "package": "pillow", "version": "13.0.0", "expires": "2027-01-31"}


def _audit(version: str = "13.0.0", vuln_id: str = "CVE-1", fixes: tuple[str, ...] = (), package: str = "pillow") -> dict:
    vuln = {"id": vuln_id, "aliases": ["GHSA-1"], "fix_versions": list(fixes)}
    return {"dependencies": [{"name": "alpha", "version": "1.0", "vulns": []}, {"name": package, "version": version, "vulns": [vuln]}]}


def _still_affected(package: str) -> tuple[str, set[str]]:
    return "13.0.0", {"GHSA-1", "CVE-1"}


def _unreachable(package: str) -> tuple[str, set[str]]:
    raise OSError("offline")


@pytest.mark.parametrize(
    ("report", "today", "latest", "reason"),
    [
        (_audit(), date(2027, 1, 31), _still_affected, None),
        (_audit(), date(2027, 1, 1), lambda name: ("13.0.1", {"GHSA-1"}), None),
        (_audit(), date(2027, 2, 1), _still_affected, "exception expired"),
        (_audit(fixes=("13.1.0",)), date(2027, 1, 1), _still_affected, "names a fixed version"),
        (_audit(), date(2027, 1, 1), lambda name: ("13.1.0", set()), "13.1.0 is published without this advisory"),
        (_audit(), date(2027, 1, 1), _unreachable, "PyPI could not be asked"),
        (_audit(vuln_id="CVE-2"), date(2027, 1, 1), _still_affected, "no recorded exception"),
        (_audit(version="12.3.0"), date(2027, 1, 1), _still_affected, "no recorded exception"),
        (_audit(package="other"), date(2027, 1, 1), _still_affected, "no recorded exception"),
    ],
)
def test_a_vulnerability_exception_is_narrow_and_dated(report, today, latest, reason) -> None:
    judged = sg.judge_python_audit(report, [EXCEPTION], today=today, latest=latest)
    assert judged["ok"] is (reason is None)
    if reason is None:
        assert [row["id"] for row in judged["accepted"]] == ["CVE-1"] and not judged["unresolved"]
    else:
        assert not judged["accepted"] and reason in judged["unresolved"][0]["reason"]


def test_an_exception_without_an_end_date_or_an_empty_audit_never_passes() -> None:
    undated = {key: value for key, value in EXCEPTION.items() if key != "expires"}
    assert sg.judge_python_audit(_audit(), [undated], today=date(2027, 1, 1), latest=_still_affected)["ok"] is False
    assert sg.judge_python_audit({"dependencies": []}, [EXCEPTION], today=date(2027, 1, 1), latest=_still_affected)["ok"] is False


def test_pypi_lookup_refuses_anything_but_a_package_name() -> None:
    with pytest.raises(ValueError):
        sg.pypi_latest("../../evil")


def test_recorded_vulnerability_exceptions_match_a_locked_version_and_an_unused_module() -> None:
    dispositions = json.loads((ROOT / "_architecture/release/security/static_security_dispositions_v1.json").read_text(encoding="utf-8"))
    lock = (ROOT / "packaging/macos/requirements-macos-arm64.lock").read_text(encoding="utf-8")
    for row in dispositions["vulnerability_dispositions"]:
        date.fromisoformat(row["expires"])
        assert row["rationale"] and row["evidence"]
        assert f"\n{row['package']}=={row['version']} " in lock, f"remove the exception for {row['id']}: that version is no longer locked"
    users = [
        path.relative_to(ROOT).as_posix()
        for folder in ("backend/app", "scripts", "packaging")
        for path in (ROOT / folder).rglob("*.py")
        if "ImageMath" in path.read_text(encoding="utf-8")
    ]
    assert users == [], "the Pillow exception (CVE-2026-137940) rests on ImageMath not being used"


@pytest.mark.parametrize(("stdout", "judged", "status"), [
    (json.dumps(_audit()), {"ok": True, "audited": 2, "accepted": [{"package": "pillow", "version": "13.0.0", "id": "CVE-1"}], "unresolved": []}, "PASS"),
    (json.dumps(_audit()), {"ok": False, "audited": 2, "accepted": [], "unresolved": [{"package": "pillow", "version": "13.0.0", "id": "CVE-1", "reason": "exception expired"}]}, "FAIL"),
    (json.dumps({"dependencies": [{"name": "alpha", "version": "1.0", "vulns": []}]}), {"ok": True, "audited": 1, "accepted": [], "unresolved": []}, "FAIL"),
    ("not json", None, "FAIL"),
])
def test_release_audit_passes_only_on_an_accepted_finding(monkeypatch, stdout, judged, status) -> None:
    monkeypatch.setattr(certify_release, "gate_command", lambda name, cmd: certify_release.Gate(name, "FAIL", "pip-audit found something"))
    monkeypatch.setattr(certify_release.subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout, ""))
    monkeypatch.setattr(certify_release, "judge_python_audit", lambda report, rows, today: judged)
    assert certify_release.gate_python_audit("python_audit", ["pip-audit"]).status == status


def test_shell_true_is_detected(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("import subprocess\nsubprocess.run('ls', shell = True)\n", encoding="utf-8")
    assert sg.shell_true_uses(tmp_path, ["pkg"]) == ["pkg/m.py:2"]


def test_lock_integrity_rejects_an_unhashed_entry(tmp_path: Path) -> None:
    lock = tmp_path / "req.lock"
    lock.write_text("alpha==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\nbeta==2.0\n", encoding="utf-8")
    package_lock = tmp_path / "package-lock.json"
    package_lock.write_text(json.dumps({"packages": {"": {}, "node_modules/x": {"version": "1", "integrity": "sha512-AAAA"}}}), encoding="utf-8")
    report = sg.lock_integrity(lock, package_lock)
    assert report["python_unhashed"] == ["beta"] and report["ok"] is False


def test_sboms_are_deterministic_and_scope_the_gui_runtime() -> None:
    lock = ROOT / "packaging/macos/requirements-macos-arm64.lock"
    first = sg.python_sbom(lock, root=ROOT, app_version="0.0.0")
    assert first == sg.python_sbom(lock, root=ROOT, app_version="0.0.0")
    names = {row["name"] for row in first["components"]}
    assert {"fastapi", "pywebview", "pyinstaller"} <= names
    assert all(row["purl"].startswith("pkg:pypi/") and row["hashes"] for row in first["components"])

    gui = sg.npm_sbom(ROOT / "frontend/package-lock.json", root=ROOT, runtime_roots=["react", "react-dom"], app_version="0.0.0")
    scopes = {row["name"]: row["scope"] for row in gui["components"]}
    assert scopes["react"] == scopes["react-dom"] == scopes["scheduler"] == "required"
    assert scopes["vite"] == "excluded"


def test_model_engine_sbom_lists_the_pinned_archive_and_every_installed_file() -> None:
    manifest_path = ROOT / "packaging/engine/llama-cpp.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    spec = manifest["targets"]["macos-arm64"]
    bom = sg.native_engine_sbom(manifest_path, target="macos-arm64", root=ROOT, app_version="0.0.0")
    assert bom == sg.native_engine_sbom(manifest_path, target="macos-arm64", root=ROOT, app_version="0.0.0")
    archive, *files = bom["components"]
    assert archive["purl"] == f"pkg:github/ggml-org/llama.cpp@{manifest['release']}"
    assert archive["hashes"] == [{"alg": "SHA-256", "content": spec["sha256"]}]
    assert archive["licenses"] == [{"license": {"id": "MIT"}}]
    assert [row["name"] for row in files] == [member["install"] for member in spec["members"]]
    assert all(row["scope"] == "required" and len(row["hashes"][0]["content"]) == 64 for row in bom["components"])
    assert bom["metadata"]["properties"] == [{"name": "mucaro:source", "value": "packaging/engine/llama-cpp.json"}]


def test_loopback_only_classification() -> None:
    assert sg.loopback_only(["127.0.0.1:8000", "::1:8000"])
    assert not sg.loopback_only(["0.0.0.0:8000"])
    assert not sg.loopback_only(["192.168.1.4:8000", "127.0.0.1:1"])
    assert not sg.loopback_only([])


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")
def test_listening_addresses_see_a_real_all_interfaces_bind() -> None:
    loopback = socket.socket()
    public = socket.socket()
    try:
        loopback.bind(("127.0.0.1", 0))
        loopback.listen()
        public.bind(("0.0.0.0", 0))
        public.listen()
        addresses = sg.listening_addresses(os.getpid())
        assert f"127.0.0.1:{loopback.getsockname()[1]}" in addresses
        assert f"0.0.0.0:{public.getsockname()[1]}" in addresses
        assert not sg.loopback_only(addresses)
    finally:
        loopback.close()
        public.close()


def test_expat_refuses_amplification() -> None:
    assert sg.xml_amplification_protected()["ok"] is True
