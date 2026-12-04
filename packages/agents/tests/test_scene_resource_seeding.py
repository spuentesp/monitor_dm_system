"""Working-state resources start from the system's ``calculation`` amounts.

Live Play 2026-12-01 (Narrative Weighted): Stress and Momentum showed 0/0 for
the whole session, and "momentum_gained" had nowhere to go, because seeding
read only default/starting/max values and the built-in systems declare a
resource's starting amount as ``calculation``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from monitor_agents.loops.scene_support import seed_actor_state

_SYSTEMS = Path(__file__).resolve().parents[2] / "data-layer/src/monitor_data/data/builtin_systems.json"


def _system(name: str) -> dict[str, Any]:
    data = json.loads(_SYSTEMS.read_text())
    items = data if isinstance(data, list) else data.get("systems", data)
    return next(s for s in items if s.get("name") == name)


def _resources(game_context: dict[str, Any], props: dict[str, Any] | None = None) -> dict[str, Any]:
    entity = {"entity_id": "pc-1", "properties": props or {"attributes": {"FOR": 0, "FIN": 0}}}
    _, resources = seed_actor_state([entity], "pc-1", game_context)
    return resources


def test_weighted_resources_start_from_their_calculation() -> None:
    resources = _resources(_system("Narrative Weighted"))
    assert (resources["STR"]["current"], resources["STR"]["max"]) == (3, 3)
    assert (resources["MOM"]["current"], resources["MOM"]["max"]) == (1, 1)


def test_pure_resources_start_from_their_calculation() -> None:
    resources = _resources(_system("Narrative Pure"))
    assert resources["RES"]["max"] == 3 and resources["MOM"]["max"] == 2


def test_formula_calculation_uses_the_actor_stats() -> None:
    game_context = {
        "core_mechanic": {"type": "d20", "formula": "1d20 + attribute"},
        "attributes": [{"name": "Grit", "abbreviation": "GRT", "min_value": 1, "max_value": 20}],
        "resources": [{"name": "Hit Points", "abbreviation": "HP", "calculation": "10 + GRT"}],
    }
    resources = _resources(game_context, {"attributes": {"GRT": 4}})
    assert resources["HP"]["max"] == 14


def test_a_stored_value_still_wins_over_the_calculation() -> None:
    props = {"attributes": {"FOR": 0}, "resources": {"Stress": {"current": 1, "max": 3}}}
    resources = _resources(_system("Narrative Weighted"), props)
    assert resources["Stress"]["current"] == 1 and resources["Stress"]["max"] == 3
