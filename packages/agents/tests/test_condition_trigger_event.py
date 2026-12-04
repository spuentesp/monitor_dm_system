"""Condition triggers are matched against the turn, not a success-level label.

Live Play 2026-12-01 (Narrative Weighted): every successful turn added
"hasted" and "blessed". The trigger check embedded the bare event
"success_level:success", which nomic-embed-text places ~0.43 from the short
triggers "magical speed" and "divine favor", above the 0.40 match cut. With
the turn's own text those triggers fire only when the fiction is about them.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from monitor_agents.loops.scene_support import derive_state_deltas

_GAME = {
    "core_mechanic": {"type": "d20"},
    "conditions": [
        {"name": "hasted", "trigger": "magical speed"},
        {"name": "blessed", "trigger": "divine favor"},
    ],
}


async def _events(user_input: str | None, narrative: str | None) -> list[str]:
    seen: list[str] = []

    async def fake_triggers(self: Any, event: str, context: dict[str, Any]) -> list[dict[str, Any]]:
        seen.append(event)
        return []

    with patch("monitor_agents.game_system.GameSystemRuntime.check_condition_triggers", fake_triggers):
        await derive_state_deltas({"success_level": "success", "effects": []}, user_input, narrative, {}, _GAME)
    return seen


@pytest.mark.asyncio
async def test_trigger_event_is_the_turn_text() -> None:
    events = await _events("I pick the lock on the cargo hatch.", "The hatch opens.")
    assert len(events) == 1
    assert "pick the lock" in events[0] and "hatch opens" in events[0]
    assert "success_level:" not in events[0]


@pytest.mark.asyncio
async def test_no_turn_text_means_no_trigger_check() -> None:
    check = AsyncMock(return_value=[{"name": "hasted"}])
    with patch("monitor_agents.game_system.GameSystemRuntime.check_condition_triggers", check):
        _, tags = await derive_state_deltas({"success_level": "success", "effects": []}, None, None, {}, _GAME)
    # effects/risk preview are empty too, so nothing describes the turn.
    assert tags == [] and not check.await_count


class _FlatRetriever:
    """Every trigger scores 0.1: far below the similarity cut."""

    async def nearest(self, query, candidates, *, top_k=1, candidates_key=None):  # type: ignore[no-untyped-def]
        from monitor_data.retrieval import Scored

        return [Scored(candidate=c, index=i, score=0.1) for i, c in enumerate(candidates)][:top_k]


@pytest.mark.asyncio
@pytest.mark.parametrize(("hp", "fires"), [(0, True), (5, False)])
async def test_a_tracked_number_decides_its_own_trigger(hp: int, fires: bool) -> None:
    """Turn prose rarely reads like "HP drops to 0", so after the cut moved
    from 0.40 to 0.48 a number-gated condition must not depend on similarity."""
    from monitor_agents.game_system._tracks_conditions import check_condition_triggers
    from monitor_agents.game_system._types import build_system_data

    sd = build_system_data(
        {"core_mechanic": {"type": "d20"}, "conditions": [{"name": "Unconscious", "trigger": "HP drops to 0"}]}
    )
    with patch("monitor_data.retrieval.default_retrieval_service", return_value=_FlatRetriever()):
        hits = await check_condition_triggers(
            sd, "failure: the orc's axe takes you off your feet", {"track_values": {"HP": hp}}
        )
    assert [c["name"] for c in hits] == (["Unconscious"] if fires else [])
