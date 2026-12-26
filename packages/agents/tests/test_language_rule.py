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
