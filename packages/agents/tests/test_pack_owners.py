"""Every pack is made with its owner, or its owner's pack list hides it (I-1)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from monitor_agents.services.pack_service import KnowledgePackService
from monitor_data.schemas.knowledge_packs import KnowledgePackType
from monitor_data.tenancy import bind_owner


def _pack(owner: str | None) -> SimpleNamespace:
    fields: dict[str, Any] = {
        name: []
        for name in (
            "entity_archetypes",
            "axioms",
            "lore_facts",
            "entity_relationships",
            "random_tables",
            "agendas",
            "topologies",
            "tone_profiles",
            "character_profiles",
            "plot_threads",
            "source_document_ids",
        )
    }
    return SimpleNamespace(
        id=uuid4(),
        name="P",
        owner_id=owner,
        pack_type=KnowledgePackType.MISC,
        system_name=None,
        game_system_id=None,
        **fields,
    )


@pytest.mark.parametrize(("stored", "acting", "expected"), [("owner-1", None, "owner-1"), (None, "owner-2", "owner-2")])
def test_a_merged_pack_belongs_to_the_owner_of_what_was_merged(
    monkeypatch: pytest.MonkeyPatch, stored: str | None, acting: str | None, expected: str
) -> None:
    packs = {p.id: p for p in (_pack(stored), _pack(stored))}
    created: list[Any] = []
    monkeypatch.setattr("monitor_agents.services.pack_service.mongodb_get_knowledge_pack", packs.get)

    def _create(params: Any) -> Any:
        created.append(params)
        return SimpleNamespace(id=uuid4())

    monkeypatch.setattr("monitor_agents.services.pack_service.mongodb_create_knowledge_pack", _create)
    with bind_owner(acting):
        KnowledgePackService.merge_packs(list(packs))
    assert created[0].owner_id == expected
