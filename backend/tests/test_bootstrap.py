from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="POSIX bootstrap script")

# Stub interpreter: answers the version probes bootstrap_macos.sh makes, then fails anything else
# (so a selected stub stops the script at the venv step instead of installing anything).
STUB_TEMPLATE = """#!/bin/sh
case "$2" in
  *platform*) echo {version}; exit 0 ;;
  *"<= sys.version_info"*) exit {supported_rc} ;;
  *">= (3, 14)"*) exit {too_new_rc} ;;
esac
exit 1
"""


def _stub(bin_dir: Path, name: str, version: str) -> None:
    major, minor = (int(part) for part in version.split(".")[:2])
    supported = (3, 11) <= (major, minor) < (3, 14)
    too_new = (major, minor) >= (3, 14)
    path = bin_dir / name
    path.write_text(
        STUB_TEMPLATE.format(version=version, supported_rc=0 if supported else 1, too_new_rc=0 if too_new else 1),
        encoding="utf-8",
    )
    path.chmod(0o755)


def _run_bootstrap(tmp_path: Path, interpreters: dict[str, str]) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "bootstrap_macos.sh", project / "scripts" / "bootstrap_macos.sh")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "dirname").symlink_to(shutil.which("dirname"))
    for name, version in interpreters.items():
        _stub(bin_dir, name, version)
    return subprocess.run(
        [shutil.which("bash"), str(project / "scripts" / "bootstrap_macos.sh")],
        cwd=project,
        env={"PATH": str(bin_dir), "HOME": str(tmp_path)},
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )


def test_bootstrap_rejects_python_newer_than_supported(tmp_path):
    proc = _run_bootstrap(tmp_path, {"python3": "3.14.0"})

    assert proc.returncode == 2
    assert "ERROR_PYTHON_UNSUPPORTED found=3.14.0 supported=3.11-3.13" in proc.stderr
    assert not (tmp_path / "project" / ".venv").exists()


def test_bootstrap_rejects_python_older_than_supported(tmp_path):
    proc = _run_bootstrap(tmp_path, {"python3": "3.9.6"})

    assert proc.returncode == 2
    assert "ERROR_PYTHON_TOO_OLD found=3.9.6" in proc.stderr


def test_bootstrap_prefers_supported_versioned_python_over_newer_python3(tmp_path):
    proc = _run_bootstrap(tmp_path, {"python3": "3.14.0", "python3.12": "3.12.8"})

    assert "PYTHON_SELECTED python3.12 3.12.8" in proc.stdout
    assert "ERROR_PYTHON_UNSUPPORTED" not in proc.stderr


# Stub interpreter that succeeds at everything, so the script reaches the frontend step.
PASSING_PYTHON = """#!/bin/sh
if [ "$1" = "-m" ] && [ "$2" = "venv" ]; then
  mkdir -p "$3/bin" && : > "$3/bin/activate"
fi
exit 0
"""

# Stub npm: fails the way npm ci does on an interrupted install (ENOTEMPTY, exit 190) while the
# leftover folder is there, and installs once it is gone.
LEFTOVER_NPM = """#!/bin/sh
echo run >> "$NPM_CALLS"
if [ -d node_modules/date-fns ]; then
  echo "npm error ENOTEMPTY: directory not empty, rmdir node_modules/date-fns" >&2
  exit 190
fi
{body}
"""


def _run_frontend_step(
    tmp_path: Path, *, leftover: bool, npm_body: str
) -> tuple[subprocess.CompletedProcess[str], Path, int]:
    project = tmp_path / "project"
    (project / "scripts").mkdir(parents=True)
    (project / "frontend").mkdir()
    shutil.copy2(ROOT / "scripts" / "bootstrap_macos.sh", project / "scripts" / "bootstrap_macos.sh")
    if leftover:
        (project / "frontend" / "node_modules" / "date-fns" / "half").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("dirname", "grep", "rm", "mkdir"):
        (bin_dir / tool).symlink_to(shutil.which(tool, path="/usr/bin:/bin"))
    for name in ("python3.12", "python"):
        (bin_dir / name).write_text(PASSING_PYTHON, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    (bin_dir / "npm").write_text(LEFTOVER_NPM.format(body=npm_body), encoding="utf-8")
    (bin_dir / "npm").chmod(0o755)
    calls = tmp_path / "npm_calls"
    proc = subprocess.run(
        [shutil.which("bash"), str(project / "scripts" / "bootstrap_macos.sh")],
        cwd=project,
        env={"PATH": str(bin_dir), "HOME": str(tmp_path), "NPM_CALLS": str(calls)},
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    return proc, project, len(calls.read_text().splitlines()) if calls.exists() else 0


def test_bootstrap_clears_leftover_node_modules_and_retries_npm_ci_once(tmp_path):
    proc, project, npm_calls = _run_frontend_step(tmp_path, leftover=True, npm_body="mkdir -p node_modules/ok")

    assert proc.returncode == 0, proc.stderr
    assert "WARN_FRONTEND_DEPS_STALE" in proc.stderr
    assert "FRONTEND_DEPS_OK" in proc.stdout and "BOOTSTRAP_OK" in proc.stdout
    assert npm_calls == 2
    assert not (project / "frontend" / "node_modules" / "date-fns").exists()


def test_bootstrap_stops_when_npm_ci_fails_again_after_clearing(tmp_path):
    proc, _, npm_calls = _run_frontend_step(tmp_path, leftover=True, npm_body="exit 1")

    assert proc.returncode == 1
    assert npm_calls == 2
    assert "FRONTEND_DEPS_OK" not in proc.stdout


def test_bootstrap_does_not_retry_npm_ci_without_node_modules(tmp_path):
    proc, _, npm_calls = _run_frontend_step(tmp_path, leftover=False, npm_body="exit 1")

    assert proc.returncode == 1
    assert npm_calls == 1
    assert "ERROR_FRONTEND_DEPS_INSTALL" in proc.stderr
