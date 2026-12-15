"""The API's routes live in backend/app/routes/, one module per area. These checks keep the split safe:
names that tests patch on backend.app.main must be looked up there at call time, and every route is registered."""
from __future__ import annotations

import ast
import re
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import main
from backend.app.main import create_app
from backend.app.routes import AREAS
from backend.tests.test_api import make_settings

ROOT = Path(__file__).resolve().parents[2]
ROUTES_DIR = ROOT / "backend" / "app" / "routes"
TESTS_DIR = ROOT / "backend" / "tests"
PATCH_ON_MAIN = re.compile(
    r"""setattr\(\s*(?:main|main_module)\s*,\s*["'](\w+)["']|setattr\(\s*["']backend\.app\.main\.(\w+)["']"""
)


def _patched_on_main() -> set[str]:
    names: set[str] = set()
    for path in TESTS_DIR.glob("test_*.py"):
        for match in PATCH_ON_MAIN.finditer(path.read_text(encoding="utf-8")):
            names.add(match.group(1) or match.group(2))
    return names


def _module_bindings(path: Path) -> set[str]:
    """Names a route module binds at module level (imports, defs, assignments)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bound: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
        elif isinstance(node, ast.Assign):
            bound.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return bound


def _bare_uses(path: Path, names: set[str]) -> set[str]:
    """Patched names a route module reads as a bare name (which would bypass a patch on main)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id in names}


def test_names_patched_on_main_are_read_through_main() -> None:
    patched = _patched_on_main()
    assert patched, "expected tests that patch names on backend.app.main"
    for name in patched:
        assert hasattr(main, name), f"tests patch main.{name}, which main no longer defines"
    for path in sorted(ROUTES_DIR.glob("*.py")):
        assert not (_module_bindings(path) & patched), f"{path.name} binds a name tests patch on main"
        assert not _bare_uses(path, patched), f"{path.name} reads a patched name without going through main"


def test_every_area_module_registers_routes(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path))
    by_module: dict[str, int] = {}
    for route in app.router.routes:
        module = getattr(getattr(route, "endpoint", None), "__module__", "")
        by_module[module] = by_module.get(module, 0) + 1
    for area in AREAS:
        assert by_module.get(f"backend.app.routes.{area}", 0) > 0, area
    assert {path.stem for path in ROUTES_DIR.glob("*.py")} - {"__init__", "_context"} == set(AREAS)


def test_static_conversation_routes_still_win_over_the_id_route(tmp_path: Path) -> None:
    client = TestClient(create_app(make_settings(tmp_path)))
    assert client.get("/conversations/activity").json()["status"] == "CONVERSATION_ACTIVITY_OK"
