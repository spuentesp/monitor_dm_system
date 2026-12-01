"""MP-10/MP-11: a world survives export → payload → CanonKeeper import.

Hermetic: the "Neo4j" on the import side is an in-memory recorder behind
``CanonKeeper.call_tool``, so this exercises the real payload builder, the
real cleaner and the real import routine, and checks the graph it would write.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

import pytest

from monitor_agents.canonkeeper.agent import CanonKeeper
from monitor_data.interop.marketplace_payloads import WORLD_FORMAT, build_world_payload
from monitor_data.schemas.entities import EntityCreate
from monitor_data.schemas.facts import AxiomCreate, FactCreate
from monitor_data.schemas.relationships import RelationshipCreate

# The tools' own input schemas: a param dict the real tool would reject must
# fail here too, not only "work" against the recorder.
_SCHEMA_OF = {
    "neo4j_create_entity": EntityCreate,
    "neo4j_create_fact": FactCreate,
    "neo4j_create_axiom": AxiomCreate,
    "neo4j_create_relationship": RelationshipCreate,
}

OWNER = str(uuid4())
SOURCE_DOC = str(uuid4())
GUARD_A, GUARD_B, TOWN, HUMAN, ORDER = (str(uuid4()) for _ in range(5))
LISTING = str(uuid4())


def _export() -> dict[str, Any]:
    """What neo4j_export_world_canon returns for a small world."""
    return {
        "universe": {"name": "Ashfall", "description": "A city of embers", "genre": "fantasy", "tone": "grim"},
        "entities": [
            {"id": HUMAN, "name": "Human", "entity_type": "concept", "is_archetype": True, "canon_level": "canon"},
            {
                "id": GUARD_A,
                "name": "Guard",
                "entity_type": "character",
                "is_archetype": False,
                "archetype_id": HUMAN,
                "description": "Gate guard",
                "properties": json.dumps({"rank": "sergeant", "owner_id": OWNER, "home_universe_id": str(uuid4())}),
                "state_tags": ["armed"],
                "canon_level": "canon",
                "universe_id": str(uuid4()),
            },
            {
                "id": GUARD_B,
                "name": "Guard",
                "entity_type": "character",
                "is_archetype": False,
                "archetype_id": HUMAN,
                "description": "Wall guard",
                "properties": {"notes": SOURCE_DOC},
                "canon_level": "canon",
            },
            {"id": TOWN, "name": "Ashfall Gate", "entity_type": "location", "is_archetype": False},
            {"id": ORDER, "name": "Ember Order", "entity_type": "organization", "is_archetype": False},
            {"id": str(uuid4()), "name": "Forgotten", "entity_type": "character", "canon_level": "retconned"},
        ],
        "facts": [
            {
                "id": str(uuid4()),
                "statement": "The first guard watches the gate.",
                "fact_type": "state",
                "canon_level": "canon",
                "entity_ids": [GUARD_A, TOWN],
                "source_ids": [SOURCE_DOC],
            },
            {"id": str(uuid4()), "statement": "", "canon_level": "canon"},
            # CanonKeeper commits pack lore with canon_level "proposed": still canon in Neo4j.
            {"id": str(uuid4()), "statement": "The Order taxes the gate.", "canon_level": "proposed"},
            {"id": str(uuid4()), "statement": "Players know the twist.", "canon_level": "player_knowledge"},
        ],
        "axioms": [
            {"id": str(uuid4()), "statement": "Fire never dies here.", "domain": "physics"},
            {"id": str(uuid4()), "statement": "Ash falls daily.", "domain": "physics", "canon_level": "proposed"},
        ],
        "relationships": [
            {"type": "LOCATED_IN", "properties": {"created_at": "x"}, "from_id": GUARD_A, "to_id": TOWN},
            {"type": "MEMBER_OF", "properties": {"category": "membership"}, "from_id": GUARD_B, "to_id": ORDER},
            {"type": "NOT_A_REAL_TYPE", "properties": {}, "from_id": GUARD_A, "to_id": GUARD_B},
            {"type": "KNOWS", "properties": {}, "from_id": GUARD_A, "to_id": str(uuid4())},
        ],
        "has_source_provenance": True,
    }


class FakeGraph:
    """Records what CanonKeeper would write, minting ids like Neo4j would."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        self.facts: list[dict[str, Any]] = []
        self.axioms: list[dict[str, Any]] = []
        self.relationships: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.fail_on = fail_on

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> str:
        params = arguments["params"]
        self.calls.append(tool)
        _SCHEMA_OF[tool](**params)  # raises like the real tool would
        if self.fail_on and params.get("name") == self.fail_on:
            return "Validation error: boom"
        new_id = str(uuid4())
        if tool == "neo4j_create_entity":
            if params["archetype_id"] is not None:
                assert params["archetype_id"] in self.entities, "archetype must be created first"
            self.entities[new_id] = params
        elif tool == "neo4j_create_fact":
            self.facts.append(params)
        elif tool == "neo4j_create_axiom":
            self.axioms.append(params)
        elif tool == "neo4j_create_relationship":
            self.relationships.append(params)
        return json.dumps({"id": new_id})


@pytest.fixture
def keeper_and_graph(monkeypatch: pytest.MonkeyPatch) -> tuple[CanonKeeper, FakeGraph]:
    keeper = CanonKeeper()
    graph = FakeGraph()
    monkeypatch.setattr(keeper, "call_tool", graph.call_tool)
    return keeper, graph


def test_payload_has_no_internal_ids() -> None:
    payload = build_world_payload(_export())
    blob = json.dumps(payload)

    assert payload["format"] == WORLD_FORMAT
    for private in (OWNER, SOURCE_DOC, GUARD_A, GUARD_B, TOWN, HUMAN, ORDER):
        assert private not in blob
    assert "universe_id" not in blob and "owner_id" not in blob
    # Content-only properties survive.
    guard = next(e for e in payload["entities"] if e["description"] == "Gate guard")
    assert guard["properties"] == {"rank": "sergeant"}


def test_payload_drops_invalid_items() -> None:
    payload = build_world_payload(_export())

    assert "Forgotten" not in [e["name"] for e in payload["entities"]]  # retconned
    statements = [f["statement"] for f in payload["facts"]]
    # empty statement and player-meta dropped; committed "proposed" lore kept
    assert statements == ["The first guard watches the gate.", "The Order taxes the gate."]
    assert len(payload["axioms"]) == 2
    types = sorted(r["type"] for r in payload["relationships"])
    assert types == ["LOCATED_IN", "MEMBER_OF"]  # unknown type and dangling end dropped


async def test_round_trip_preserves_the_world(keeper_and_graph: tuple[CanonKeeper, FakeGraph]) -> None:
    keeper, graph = keeper_and_graph
    payload = json.loads(json.dumps(build_world_payload(_export())))  # as stored in Mongo
    universe_id = uuid4()

    outcome = await keeper.import_world_payload(payload, universe_id=universe_id, listing_id=LISTING)

    assert outcome["error_count"] == 0
    assert outcome["counts"] == {"entities": 5, "facts": 2, "axioms": 2, "relationships": 2}
    by_desc = {p["description"]: (eid, p) for eid, p in graph.entities.items()}
    human_id = next(eid for eid, p in graph.entities.items() if p["name"] == "Human")

    # Two same-named guards stay two distinct instances of the Human archetype.
    gate_id, gate = by_desc["Gate guard"]
    wall_id, wall = by_desc["Wall guard"]
    assert gate_id != wall_id
    assert gate["is_archetype"] is False and wall["is_archetype"] is False
    assert gate["archetype_id"] == human_id and wall["archetype_id"] == human_id
    assert graph.entities[human_id]["is_archetype"] is True
    assert gate["state_tags"] == ["armed"]
    assert all(p["universe_id"] == str(universe_id) for p in graph.entities.values())
    assert gate["properties"] == {"rank": "sergeant", "imported_from_listing": LISTING}

    # Relationships connect the right copies.
    town_id = next(eid for eid, p in graph.entities.items() if p["name"] == "Ashfall Gate")
    order_id = next(eid for eid, p in graph.entities.items() if p["name"] == "Ember Order")
    rels = {(r["rel_type"], r["from_entity_id"], r["to_entity_id"]) for r in graph.relationships}
    assert rels == {("LOCATED_IN", gate_id, town_id), ("MEMBER_OF", wall_id, order_id)}
    member = next(r for r in graph.relationships if r["rel_type"] == "MEMBER_OF")
    assert member["category"] == "membership"

    # Facts link to the new ids; axioms arrive as canon.
    assert graph.facts[0]["entity_ids"] == [gate_id, town_id]
    assert graph.facts[0]["properties"] == {"imported_from_listing": LISTING}
    assert [a["statement"] for a in graph.axioms] == ["Fire never dies here.", "Ash falls daily."]
    assert all(a["canon_level"] == "canon" for a in graph.axioms)
    assert graph.facts[1]["canon_level"] == "proposed"


async def test_one_failed_entity_does_not_abort_the_import(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = CanonKeeper()
    graph = FakeGraph(fail_on="Ember Order")
    monkeypatch.setattr(keeper, "call_tool", graph.call_tool)
    payload = build_world_payload(_export())

    outcome = await keeper.import_world_payload(payload, universe_id=uuid4(), listing_id=LISTING)

    assert outcome["counts"]["entities"] == 4
    assert outcome["counts"]["relationships"] == 1  # MEMBER_OF lost its endpoint
    assert outcome["error_count"] == 2


async def test_import_rejects_non_world_payload(keeper_and_graph: tuple[CanonKeeper, FakeGraph]) -> None:
    keeper, graph = keeper_and_graph
    with pytest.raises(ValueError):
        await keeper.import_world_payload({"format": "nope"}, universe_id=uuid4(), listing_id=LISTING)
    assert graph.calls == []
