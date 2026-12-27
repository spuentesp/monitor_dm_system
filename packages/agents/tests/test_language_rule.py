"""Every text the player reads is asked for in the player's language (P-8)."""

from __future__ import annotations

import pytest
from monitor_agents.gm_agent import _GMReActSignature, _GMSignatureExtract
from monitor_agents.narrator.narrator import NarratorSignature
from monitor_agents.utils.language_rule import LANGUAGE_RULE


@pytest.mark.parametrize(
    ("signature", "field"),
    [
        (NarratorSignature, "narrative_text"),
        (NarratorSignature, "suggested_actions"),
        (_GMReActSignature, "narrative_draft"),
        (_GMReActSignature, "pushback_prompt"),
        (_GMSignatureExtract, "narrative_draft"),
    ],
)
def test_player_facing_outputs_carry_the_language_rule(signature: type, field: str) -> None:
    desc = signature.output_fields[field].json_schema_extra["desc"]
    assert LANGUAGE_RULE in desc


def test_the_rule_names_the_players_language_and_keeps_names() -> None:
    assert "language the player writes in" in LANGUAGE_RULE
    assert "names" in LANGUAGE_RULE


def test_an_opening_written_before_the_player_speaks_follows_the_world() -> None:
    """An opening came out in English for a Spanish world: no player text yet to follow."""
    assert "before the player has written" in LANGUAGE_RULE
    assert "story premise" in LANGUAGE_RULE


@pytest.mark.parametrize(
    ("module", "signature", "field"),
    [
        ("monitor_agents.simulacrum.simulacrum", "OpportunistSimulacrumSignature", "proposed_move"),
        ("monitor_agents.simulacrum.simulacrum", "RealistSimulacrumSignature", "proposed_move"),
        ("monitor_agents.simulacrum.simulacrum", "CouncilReconcilerSignature", "final_decision"),
        ("monitor_agents.simulacrum.simulacrum", "CouncilReconcilerSignature", "summary"),
        ("monitor_agents.story.story", "StoryLedgerSignature", "summary"),
        ("monitor_agents.narrator.narrator", "NarratorSignature", "proposed_changes"),
    ],
)
def test_what_the_world_records_is_asked_for_in_the_worlds_language(module: str, signature: str, field: str) -> None:
    """P-8: off-screen moves, play facts and the ledger mixed in other languages too."""
    import importlib

    from monitor_agents.utils.language_rule import WORLD_LANGUAGE_RULE

    sig = getattr(importlib.import_module(module), signature)
    assert WORLD_LANGUAGE_RULE in sig.output_fields[field].json_schema_extra["desc"]


def test_the_scene_recap_is_asked_for_in_the_players_language() -> None:
    from monitor_agents.narrator.scene_recap import SceneRecapSignature

    assert LANGUAGE_RULE in SceneRecapSignature.output_fields["recap"].json_schema_extra["desc"]
