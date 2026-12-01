"""MP-10: neo4j_export_world_canon maps query rows (the Cypher itself needs a live
Neo4j and is covered only by an integration run)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from monitor_data.tools.neo4j_tools import world_export


class FakeClient:
    def __init__(self, results: list[list[dict[str, Any]]]) -> None:
        self._results = results
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute_read(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return self._results.pop(0)


def test_missing_universe_returns_empty_export(monkeypatch: pytest.MonkeyPatch) -> None:
    client = FakeClient([[]])
    monkeypatch.setattr(world_export, "get_neo4j_client", lambda: client)

    out = world_export.neo4j_export_world_canon(uuid4())

    assert out["universe"] is None and out["entities"] == [] and out["has_source_provenance"] is False
    assert len(client.calls) == 1


def test_rows_are_mapped_and_provenance_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    uid, e1, e2, arch = (str(uuid4()) for _ in range(4))
    client = FakeClient(
        [
            [{"name": "Ashfall", "description": "d", "genre": "g", "tone": "t", "tech_level": None}],
            [
                {"e": {"id": e1, "name": "Mira"}, "archetype_id": arch, "sourced": False},
                {"e": {"id": e2, "name": "Inn"}, "archetype_id": None, "sourced": False},
            ],
            [{"f": {"statement": "Mira runs the inn."}, "entity_ids": [e1, None, e2], "sourced": True}],
            [{"a": {"statement": "Fire never dies."}, "sourced": False}],
            [{"type": "LOCATED_IN", "props": {"since": "always"}, "from_id": e1, "to_id": e2}],
        ]
    )
    monkeypatch.setattr(world_export, "get_neo4j_client", lambda: client)

    out = world_export.neo4j_export_world_canon(uid)

    assert out["universe"]["name"] == "Ashfall"
    assert out["entities"][0]["archetype_id"] == arch
    assert out["facts"][0]["entity_ids"] == [e1, e2]
    assert out["axioms"] == [{"statement": "Fire never dies."}]
    assert out["relationships"] == [
        {"type": "LOCATED_IN", "properties": {"since": "always"}, "from_id": e1, "to_id": e2}
    ]
    assert out["has_source_provenance"] is True
    # Every query is scoped to the universe; play-history filters are in the Cypher.
    assert all(params["uid"] == uid for _, params in client.calls)
    fact_query = client.calls[2][0]
    assert "NOT f:Event" in fact_query and "SUPPORTED_BY]->(:Scene)" in fact_query
    assert client.calls[1][1]["levels"] == ["canon", "rumor", "character_belief"]
