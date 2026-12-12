"""SYS-6: importing code during a test run must never load the developer's .env.

Regression for a leak where `scripts/_shared_vtm.py` called `load_dotenv` at
import; `tests/unit/test_vtm_dice_formatter.py` imports it at collection, so a
local `.env` (e.g. MONITOR_AUTH_DISABLED=true) reached every xdist worker and
failed ~160 auth/ownership tests locally while CI (no .env) stayed green.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

import scripts._shared_vtm as shared_vtm

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_shared_vtm_skips_dotenv_when_flag_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("MONITOR_LEAK_PROBE=from-dotenv\n")
    monkeypatch.setattr(shared_vtm, "_REPO_ROOT", tmp_path)
    monkeypatch.setenv("MONITOR_SKIP_DOTENV", "1")
    monkeypatch.delenv("MONITOR_LEAK_PROBE", raising=False)

    shared_vtm.load_repo_dotenv()

    assert "MONITOR_LEAK_PROBE" not in os.environ


def test_shared_vtm_loads_dotenv_without_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text(
        "MONITOR_LEAK_PROBE=from-dotenv\nMONITOR_LEAK_KEEP=from-dotenv\n"
    )
    (tmp_path / ".env.tokens").write_text("MONITOR_LEAK_TOKEN=from-tokens\n")
    monkeypatch.setattr(shared_vtm, "_REPO_ROOT", tmp_path)
    monkeypatch.setenv("MONITOR_SKIP_DOTENV", "")
    monkeypatch.setenv("MONITOR_LEAK_KEEP", "from-shell")
    # Register the keys with monkeypatch so load_dotenv's writes are undone.
    monkeypatch.setenv("MONITOR_LEAK_PROBE", "placeholder")
    monkeypatch.delenv("MONITOR_LEAK_PROBE")
    monkeypatch.setenv("MONITOR_LEAK_TOKEN", "placeholder")
    monkeypatch.delenv("MONITOR_LEAK_TOKEN")

    shared_vtm.load_repo_dotenv()

    assert os.environ["MONITOR_LEAK_PROBE"] == "from-dotenv"
    assert os.environ["MONITOR_LEAK_TOKEN"] == "from-tokens"
    assert os.environ["MONITOR_LEAK_KEEP"] == "from-shell"  # override=False


def _module_level_dotenv_calls(path: Path) -> list[int]:
    """Line numbers of load_dotenv() calls that run at import (not inside a def/class)."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[int] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "load_dotenv":
                hits.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return hits


def test_no_import_time_load_dotenv_in_importable_code() -> None:
    """Scripts and package sources must load .env inside a function, not at import.

    Allowed exceptions honour MONITOR_SKIP_DOTENV or the RUN_INTEGRATION gate
    explicitly before calling load_dotenv.
    """
    allowed = {
        REPO_ROOT / "packages/cli/src/monitor_cli/main.py",  # guarded by MONITOR_SKIP_DOTENV
        REPO_ROOT / "tests/conftest.py",  # guarded by RUN_INTEGRATION / RUN_E2E
    }
    roots = [
        REPO_ROOT / "scripts",
        *sorted((REPO_ROOT / "packages").glob("*/src")),
        REPO_ROOT / "packages/ui/backend/src",
    ]
    offenders = []
    for root in roots:
        for path in root.rglob("*.py"):
            if path in allowed or ".venv" in path.parts or "node_modules" in path.parts:
                continue
            offenders += [
                f"{path.relative_to(REPO_ROOT)}:{line}" for line in _module_level_dotenv_calls(path)
            ]
    assert offenders == [], f"import-time load_dotenv() leaks a local .env into tests: {offenders}"
