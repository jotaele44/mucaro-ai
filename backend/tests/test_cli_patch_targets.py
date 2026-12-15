"""Guard against inert patches after the cli.py split.

Tests patch helpers on ``backend.app.cli`` (for example ``_command_output`` or
``build_release_dashboard_report``). The command handlers now live in
``backend.app.cli_commands``. If a command module reads one of those names as
its own global, a patch on ``cli`` no longer reaches it: the test keeps
passing but stops testing anything. Command modules must read patched names
through the ``cli`` module (``_cli.<name>``).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from backend.app import cli

TESTS_DIR = Path(__file__).resolve().parent
COMMANDS_DIR = Path(cli.__file__).resolve().parent / "cli_commands"

_PATCH_PATTERNS = (
    re.compile(r"(?:setattr|patch\.object)\(\s*(?:cli|cli_module|_cli)\s*,\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"),
    re.compile(r"[\"'](?:backend\.)?app\.cli\.([A-Za-z_][A-Za-z0-9_]*)[\"']"),
)


def _patched_names() -> set[str]:
    names: set[str] = set()
    for path in TESTS_DIR.glob("*.py"):
        if path.name == Path(__file__).name:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in _PATCH_PATTERNS:
            names.update(pattern.findall(text))
    return names


def _command_modules() -> list[Path]:
    return sorted(path for path in COMMANDS_DIR.glob("*.py") if path.name != "__init__.py")


def _bare_reads(tree: ast.AST, names: set[str]) -> list[tuple[str, int]]:
    hits: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in names:
            hits.append((node.id, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if bound in names:
                    hits.append((bound, node.lineno))
    return hits


def test_scan_finds_the_patched_names() -> None:
    names = _patched_names()
    assert {"_command_output", "_gh_json", "build_release_dashboard_report"} <= names
    assert len(names) >= 20


def test_every_patched_name_exists_on_cli() -> None:
    missing = sorted(name for name in _patched_names() if not hasattr(cli, name))
    assert missing == []


def test_command_modules_exist() -> None:
    assert len(_command_modules()) >= 6


def test_command_modules_read_patched_names_through_cli() -> None:
    names = _patched_names()
    offenders: list[str] = []
    for path in _command_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for name, line in _bare_reads(tree, names):
            offenders.append(f"{path.name}:{line} reads {name} without going through cli")
    assert offenders == []
