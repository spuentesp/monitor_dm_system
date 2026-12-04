"""Roll-under systems get the GM's difficulty translated, not copied.

Live Play 2026-12-01 (Narrative Weighted): the GM rated "shove the guard and
run" as DC 12 ("standard" on its meet-or-beat scale) and the resolver used 12
as the roll-under *target*, which made a standard task easier than the base
target 10, and a harder one easier still.
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from monitor_agents import resolver as rmod
from monitor_agents.gm_awareness import ActionType, CausalityAction, IntentType, RollNecessity
from monitor_agents.gm_tools.contracts import GMVerdict

_SYSTEMS = Path(__file__).resolve().parents[2] / "data-layer/src/monitor_data/data/builtin_systems.json"


def _system(name: str) -> dict[str, Any]:
    data = json.loads(_SYSTEMS.read_text())
    items = data if isinstance(data, list) else data.get("systems", data)
    return next(s for s in items if s.get("name") == name)


def _verdict(dc: int, **over: Any) -> GMVerdict:
    fields: dict[str, Any] = {
        "intent_type": IntentType.ACTION,
        "action_type": ActionType.COMBAT,
        "roll_necessity": RollNecessity.PROPOSE_ROLL,
        "causality_action": CausalityAction.ACCEPT,
        "declares_outcome": False,
        "suggested_stat": "FOR",
        "suggested_dc": dc,
    }
    fields.update(over)
    return GMVerdict(**fields)


async def _resolve(game_context: dict[str, Any], verdict: GMVerdict) -> dict[str, Any]:
    resolver = rmod.Resolver(gm_agent=types.SimpleNamespace(decide=AsyncMock(return_value=verdict)))
    routed = {"action_type": "combat", "stat_name": "FOR", "difficulty_class": 12, "subsystem_hint": None}
    with patch(
        "monitor_agents.game_system._action_routing.infer_action_context",
        AsyncMock(return_value=routed),
    ):
        result, _ = await resolver.resolve_turn(
            "scene",
            "I shove the guard aside and run for the hatch",
            {"entities": [{"properties": {"attributes": {"FOR": 0}}}], "turns": []},
            game_context=_system("Narrative Weighted") if game_context is None else game_context,
            play_mode="dice_game_system",
        )
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gm_dc", "target"),
    [
        (12, 10),  # standard sits on the declared base target
        (10, 12),  # easy: a higher roll-under target
        (15, 7),  # hard: a lower one
        (25, 7),  # never past the ladder's overwhelming setback (-3)
        (4, 13),  # nor past its overwhelming edge (+3)
    ],
)
async def test_weighted_target_moves_from_the_base_against_gm_difficulty(gm_dc: int, target: int) -> None:
    result = await _resolve(None, _verdict(gm_dc))
    assert result["roll_under"] is True
    assert result["difficulty_class"] == target


@pytest.mark.asyncio
async def test_pushback_proposal_uses_the_same_translation_and_wording() -> None:
    verdict = _verdict(15, declares_outcome=True, causality_action=CausalityAction.PUSH_BACK)
    result = await _resolve(None, verdict)
    assert result["resolution_type"] == "forced_narrative_pushback"
    assert result["difficulty_class"] == 7
    assert "roll 7 or under" in result["pushback_prompt"]
    assert "DC" not in result["pushback_prompt"]


def _core(**core: Any) -> Any:
    return types.SimpleNamespace(_sd=types.SimpleNamespace(core=core))


def test_roll_under_without_a_declared_base_keeps_the_odds() -> None:
    gsr = _core(type="d20", formula="1d20 roll under attribute")
    # DC 12 on a d20 succeeds on 12-20 (9 faces); roll-under 9 succeeds on 1-9.
    assert rmod._gm_dc_for_system(gsr, 12) == 9


def test_meet_or_beat_systems_keep_the_gm_dc() -> None:
    gsr = _core(type="d20", formula="1d20 + modifier vs DC", success_threshold="meet or beat 10")
    assert rmod._gm_dc_for_system(gsr, 15) == 15


@pytest.mark.parametrize(
    ("natural", "target", "level"),
    [
        (1, 4, "critical_success"),  # 1 is a strong success even against a low target
        (20, 13, "critical_failure"),  # 20 is a hard complication even under a high one
        (13, 13, "success"),  # equal counts as under
        (15, 13, "partial_success"),  # within 2 over the target
        (16, 13, "failure"),
    ],
)
def test_roll_under_grading_including_naturals(natural: int, target: int, level: str) -> None:
    resolver = rmod.Resolver(gm_agent=types.SimpleNamespace(decide=AsyncMock(return_value=None)))
    gsr = rmod.GameSystemRuntime(_system("Narrative Weighted"))
    fake = types.SimpleNamespace(rolls=[natural], kept_rolls=[natural], total=natural)
    with patch.object(rmod, "roll_dice", return_value=fake):
        result = resolver._execute_roll(
            scene_id="scene",
            user_input="I shove the guard",
            action_type="combat",
            roll_type="check",
            intent_target="",
            requires_clarification=False,
            stat_name="FOR",
            dc=target,
            stat_value=0,
            base_modifier=0,
            modifier=0,
            actual_roll_mode="normal",
            gsr=gsr,
            subsystem_hint=None,
            roll_necessity="contested",
        )
    assert result["success_level"] == level, result["roll_breakdown"]
    assert result["roll_breakdown"].startswith(f"1d20({natural}) <= {target}")
