"""Guard: no route builds a data-layer pydantic model with a keyword that is not a field.

Pydantic ignores unknown keywords by default, so ``UniverseFilter(id=x)`` is not an
error: the filter is simply empty and the query returns the first row in the
database. The 2026-12-01 usability test found five of these (the Explorer
showed the wrong universe, the ego graph centred on the wrong entity and read
every universe's relationships, and pack relationship edits were silently
dropped). This scan fails the build on the next one.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import pkgutil
from pathlib import Path

from pydantic import BaseModel

import monitor_data.schemas as schemas_pkg
import monitor_ui

SRC = Path(monitor_ui.__file__).parent


def _data_models() -> dict[str, type[BaseModel]]:
    models: dict[str, type[BaseModel]] = {}
    for info in pkgutil.walk_packages(schemas_pkg.__path__, "monitor_data.schemas."):
        mod = importlib.import_module(info.name)
        for name, obj in vars(mod).items():
            if inspect.isclass(obj) and issubclass(obj, BaseModel) and obj.__module__ == mod.__name__:
                models.setdefault(name, obj)
    return models


def test_routes_do_not_pass_unknown_keywords_to_data_layer_models() -> None:
    models = _data_models()
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        # Only names this file actually imports from the data layer: routers
        # define their own models that reuse names like StoryResponse.
        imported = {
            (a.asname or a.name): a.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("monitor_data.schemas")
            for a in node.names
        }
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            model = models.get(imported.get(node.func.id, ""))
            if model is None or model.model_config.get("extra") == "forbid":
                continue
            fields = set(model.model_fields) | {f.alias for f in model.model_fields.values() if f.alias}
            offenders += [
                f"{path.relative_to(SRC)}:{node.lineno} {node.func.id}({kw.arg}=...)"
                for kw in node.keywords
                if kw.arg and kw.arg not in fields
            ]
    assert not offenders, "keyword is not a field and would be silently ignored:\n" + "\n".join(offenders)
