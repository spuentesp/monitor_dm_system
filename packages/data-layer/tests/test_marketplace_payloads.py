"""MP-10: marketplace payload sanitizers keep only portable content."""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from monitor_data.interop.marketplace_payloads import (
    sanitize_character_card,
    sanitize_character_template,
)

OWNER = str(uuid4())
UNIVERSE = str(uuid4())
DOC = str(uuid4())


def _card() -> dict:
    return {
        "spec": "chara_card_v2",
        "spec_version": "2.0",
        "data": {
            "name": "  Mira  ",
            "description": "An innkeeper.",
            "personality": "Warm.",
            "scenario": "",
            "first_mes": "Welcome!",
            "mes_example": "",
            "creator_notes": "PRIVATE GM NOTE: she is the spy",
            "system_prompt": f"universe {UNIVERSE}",
            "tags": ["inn", "npc"],
            "creator": "MONITOR",
            "owner_id": OWNER,
            "extensions": {"monitor": {"universe_id": UNIVERSE}},
            "character_book": {
                "name": "Mira lorebook",
                "entries": [
                    {
                        "keys": ["inn"],
                        "content": "The Gilded Goose.",
                        "uid": DOC,
                        "extensions": {"source_document_id": DOC},
                        "order": 10,
                    },
                    "not-an-entry",
                ],
                "scan_depth": 4,
            },
        },
    }


def test_card_keeps_portable_fields() -> None:
    out = sanitize_character_card(_card())

    data = out["data"]
    assert out["spec"] == "chara_card_v2"
    assert data["name"] == "Mira"
    assert data["description"] == "An innkeeper."
    assert data["first_mes"] == "Welcome!"
    assert data["tags"] == ["inn", "npc"]
    entry = data["character_book"]["entries"][0]
    assert entry["keys"] == ["inn"]
    assert entry["content"] == "The Gilded Goose."
    assert entry["order"] == 10
    assert entry["id"] == 0
    assert len(data["character_book"]["entries"]) == 1
    assert data["character_book"]["scan_depth"] == 4


def test_card_drops_private_and_internal_fields() -> None:
    out = sanitize_character_card(_card())
    blob = json.dumps(out)

    assert "PRIVATE GM NOTE" not in blob
    for private_id in (OWNER, UNIVERSE, DOC):
        assert private_id not in blob
    assert "extensions" not in blob
    assert out["data"]["creator_notes"] == ""
    assert out["data"]["system_prompt"] == ""


def test_card_without_name_is_rejected() -> None:
    with pytest.raises(ValueError):
        sanitize_character_card({"data": {"name": "  "}})


def test_flat_v1_card_and_world_info_entries_are_accepted() -> None:
    out = sanitize_character_card(
        {"name": "Old", "description": "v1", "character_book": {"entries": {"0": {"keys": ["k"], "content": "c"}}}}
    )

    assert out["data"]["name"] == "Old"
    assert out["data"]["character_book"]["entries"][0]["content"] == "c"


def test_template_keeps_portable_fields_and_drops_the_rest() -> None:
    out = sanitize_character_template(
        {
            "name": "Varys",
            "concept": "spymaster",
            "personality": "quiet",
            "voice": "soft",
            "first_message": "Hello.",
            "backstory_beats": ["born poor", "  ", 7, "rose high"],
            "gm_notes": "SECRET",
            "owner_id": OWNER,
            "template_id": str(uuid4()),
            "portrait_url": f"assets/{OWNER}/p.png",
        }
    )

    assert out == {
        "name": "Varys",
        "concept": "spymaster",
        "personality": "quiet",
        "voice": "soft",
        "first_message": "Hello.",
        "backstory_beats": ["born poor", "rose high"],
    }


def test_template_without_name_is_rejected() -> None:
    with pytest.raises(ValueError):
        sanitize_character_template({"concept": "nameless"})
