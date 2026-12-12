"""The narrator's refine prompt carries the settled outcome and the GM draft.

Live Play 2026-12-01 (Narrative Weighted): a roll-under success (7 <= 12) was
narrated as the guard pulling the player back, and two no-roll "trivial"
successes were narrated as the lock staying shut. The refine call built a
summary dict holding the draft and the divergence anchor, then formatted it
like a resolver dict, so the model received only the word "success". These
tests check the rendered text the model sees, not the dict keys.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from monitor_agents.gm_awareness import ActionType, CausalityAction, IntentType, RollNecessity
from monitor_agents.gm_tools.contracts import GMVerdict
from monitor_agents.narrator.agent import Narrator

_DRAFT = "The guard recovers and drags you back from the hatch."


def _verdict(roll: RollNecessity) -> GMVerdict:
    return GMVerdict(
        intent_type=IntentType.ACTION,
        action_type=ActionType.COMBAT,
        roll_necessity=roll,
        causality_action=CausalityAction.ACCEPT,
        suggested_stat="FOR",
        suggested_dc=12,
        declares_outcome=False,
        narrative_draft=_DRAFT,
        reasoning="contested shove",
    )


def _narrator(compat: str = "COMPATIBLE") -> Narrator:
    narrator = Narrator.__new__(Narrator)
    narrator.agent_type = "Narrator"
    narrator.agent_id = "narrator-1"
    narrator._generate_narrative_text = AsyncMock(return_value="Refined.")
    narrator._persist_turn = AsyncMock(return_value="turn-1")
    narrator._tone_resolver = MagicMock()
    narrator._tone_resolver.resolve_from_profile = AsyncMock(return_value="Grim.")
    narrator._compat_check = MagicMock(return_value=MagicMock(verdict=compat))
    return narrator


async def _rendered_prompt(narrator: Narrator, resolution: dict[str, Any], roll: RollNecessity) -> tuple[str, dict]:
    await narrator.narrate_turn(
        scene_id=uuid4(),
        user_input="I shove the guard aside and run for the hatch.",
        resolution=resolution,
        context={"entities": [], "memories": [], "turns": [], "source_profile": {}},
        gm_verdict=_verdict(roll),
    )
    kwargs = narrator._generate_narrative_text.await_args.kwargs
    return narrator._format_resolution(kwargs["resolution"]), kwargs


@pytest.mark.asyncio
async def test_rolled_success_reaches_the_prompt_even_when_judged_compatible() -> None:
    resolution = {
        "resolution_type": "dice",
        "success_level": "success",
        "roll_breakdown": "1d20(7) <= 10 + 0 = 10",
        "effects": ["momentum_gained"],
    }
    text, kwargs = await _rendered_prompt(_narrator("COMPATIBLE"), resolution, RollNecessity.CONTESTED)

    assert "OUTCOME (binding)" in text and "success=success" in text
    assert "1d20(7) <= 10" in text
    assert _DRAFT in text
    assert "I shove the guard aside" in text
    assert kwargs["user_input"] == "I shove the guard aside and run for the hatch."


@pytest.mark.asyncio
async def test_divergence_tells_the_model_to_rewrite_the_draft() -> None:
    resolution = {"resolution_type": "dice", "success_level": "success", "roll_breakdown": "1d20(7) <= 10 + 0 = 10"}
    text, _ = await _rendered_prompt(_narrator("DIVERGES"), resolution, RollNecessity.CONTESTED)
    assert "contradicts it" in text and "OUTCOME (binding)" in text


@pytest.mark.asyncio
async def test_trivial_turn_is_narrated_as_succeeding() -> None:
    resolution = {
        "resolution_type": "trivial",
        "success_level": "success",
        "roll_breakdown": "trivial — no roll needed",
    }
    text, _ = await _rendered_prompt(_narrator(), resolution, RollNecessity.TRIVIAL)
    assert "OUTCOME (binding)" in text and "it happens" in text
    assert _DRAFT in text


@pytest.mark.asyncio
async def test_pending_or_narrative_turns_settle_nothing() -> None:
    for resolution in (
        {"resolution_type": "propose_roll", "success_level": "pending"},
        {"resolution_type": "narrative", "success_level": "success"},
    ):
        text, _ = await _rendered_prompt(_narrator(), resolution, RollNecessity.PROPOSE_ROLL)
        assert "OUTCOME (binding)" not in text
        assert _DRAFT in text


@pytest.mark.asyncio
async def test_proposed_roll_is_marked_undecided_in_the_prompt() -> None:
    """Live Play 2026-12-01: a proposed FOR roll was narrated as already won
    ("you break past him") before the player rolled."""
    resolution = {
        "resolution_type": "propose_roll",
        "success_level": "pending",
        "stat": "FOR",
        "difficulty_class": 10,
        "roll_under": True,
    }
    text, _ = await _rendered_prompt(_narrator(), resolution, RollNecessity.PROPOSE_ROLL)
    assert "ROLL PENDING" in text and "FOR roll, succeeding on 10 or under" in text
    assert "NOT decided" in text
    assert "OUTCOME (binding)" not in text


@pytest.mark.asyncio
async def test_empty_gm_draft_still_narrates_from_the_roll() -> None:
    """A degraded GM call leaves no draft; the fallback generated with
    resolution=None and the GM's reasoning as the player's action, so the dice
    result never reached the narration."""
    narrator = _narrator()
    narrator._generate_narrative_and_proposals = AsyncMock(return_value=("Text.", [], 1, [], None))
    verdict = _verdict(RollNecessity.CONTESTED)
    verdict.narrative_draft = ""
    resolution = {"resolution_type": "dice", "success_level": "failure", "roll_breakdown": "1d20(17) <= 12 + 0 = 12"}

    await narrator.narrate_turn(
        scene_id=uuid4(),
        user_input="I shove the guard aside and run for the hatch.",
        resolution=resolution,
        context={"entities": [], "memories": [], "turns": [], "source_profile": {}},
        gm_verdict=verdict,
    )

    kwargs = narrator._generate_narrative_and_proposals.await_args.kwargs
    assert kwargs["resolution"] == resolution
    assert kwargs["user_input"] == "I shove the guard aside and run for the hatch."
