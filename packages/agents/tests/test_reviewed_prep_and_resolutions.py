"""Accepted prep NPCs and contradiction resolutions change the world (CF-5, CF-7, CF-8)."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from monitor_agents.canonkeeper.agent import CanonKeeper
from monitor_agents.plot_hooks import PlotHookAgent

# Fixed ids: parametrize ids must be the same on every xdist worker.
UNIVERSE = "00000000-0000-4000-8000-000000000001"
OLD, NEW = "00000000-0000-4000-8000-0000000000a1", "00000000-0000-4000-8000-0000000000b2"
KING = "00000000-0000-4000-8000-00000000000c"


class Graph:
    """The fact and entity tools these commits use, over a small in-memory graph."""

    def __init__(self) -> None:
        self.facts: dict[str, dict[str, Any]] = {
            OLD: {"id": OLD, "universe_id": UNIVERSE, "statement": "The king is dead",
                  "created_at": "2026-01-01T00:00:00", "entity_ids": [KING], "properties": {}},
            NEW: {"id": NEW, "universe_id": UNIVERSE, "statement": "The king greeted the party",
                  "created_at": "2026-02-01T00:00:00", "entity_ids": [KING], "properties": {}},
        }
        self.created: list[dict[str, Any]] = []
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.entities: list[dict[str, Any]] = [{"id": KING, "name": "The King"}]
        self.fail: str | None = None

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        if tool == self.fail:
            return f"Error executing tool: {tool} failed"
        if tool == "neo4j_get_fact":
            return self.facts.get(args["fact_id"])
        if tool == "neo4j_update_fact":
            self.updates.append((args["fact_id"], args["params"]))
            self.facts[args["fact_id"]].update(args["params"])
            return self.facts[args["fact_id"]]
        if tool == "neo4j_create_fact":
            self.created.append(args["params"])
            return {"id": str(uuid4())}
        if tool == "neo4j_list_entities":
            return {"entities": self.entities}
        if tool == "neo4j_create_entity":
            entity = {"id": str(uuid4()), **args["params"]}
            self.entities.append(entity)
            return {"id": entity["id"]}
        return {}


def _keeper(graph: Graph) -> CanonKeeper:
    keeper = CanonKeeper()
    keeper.call_tool = graph.call  # type: ignore[method-assign]
    return keeper


def _resolution(resolution: str, *, ids: tuple[str | None, str | None] = (OLD, NEW)) -> dict[str, Any]:
    return {
        "proposal_id": str(uuid4()),
        "content": {
            "statement": "The man at the gate was the king's twin.",
            "resolution": resolution,
            "fact_a_id": ids[0],
            "fact_b_id": ids[1],
        },
    }


@pytest.mark.parametrize(("resolution", "loser", "winner"), [("retcon_older", OLD, NEW), ("retcon_newer", NEW, OLD)])
async def test_a_retcon_retires_the_losing_fact_and_records_why(resolution: str, loser: str, winner: str) -> None:
    graph = Graph()
    proposal = _resolution(resolution)

    await _keeper(graph).commit_contradiction_resolution(proposal, UNIVERSE)  # type: ignore[arg-type]

    assert [fact_id for fact_id, _ in graph.updates] == [loser]
    retired = graph.facts[loser]
    assert (retired["status"], retired["canon_level"]) == ("superseded", "retconned")
    assert retired["properties"]["retconned_by"] == proposal["proposal_id"]
    assert "status" not in graph.facts[winner]
    [explanation] = graph.created
    assert explanation["statement"] == "The man at the gate was the king's twin."
    assert explanation["canon_level"] == "canon"
    assert explanation["entity_ids"] == [KING]
    assert f"proposal:{proposal['proposal_id']}" in explanation["properties"]["evidence_refs"]


async def test_a_retry_does_not_retcon_twice() -> None:
    graph = Graph()
    proposal = _resolution("retcon_older")
    graph.fail = "neo4j_create_fact"
    with pytest.raises(Exception):
        await _keeper(graph).commit_contradiction_resolution(proposal, UNIVERSE)  # type: ignore[arg-type]
    graph.fail = None

    await _keeper(graph).commit_contradiction_resolution(proposal, UNIVERSE)  # type: ignore[arg-type]

    assert len(graph.updates) == 1
    assert len(graph.created) == 1


@pytest.mark.parametrize("resolution", ["apparent_contradiction", "explanation_fact"])
async def test_an_explanation_keeps_both_facts(resolution: str) -> None:
    graph = Graph()
    await _keeper(graph).commit_contradiction_resolution(_resolution(resolution), UNIVERSE)  # type: ignore[arg-type]
    assert graph.updates == []
    assert len(graph.created) == 1


async def test_an_explanation_without_fact_ids_is_still_recorded() -> None:
    graph = Graph()
    await _keeper(graph).commit_contradiction_resolution(  # type: ignore[arg-type]
        _resolution("explanation_fact", ids=(None, None)), UNIVERSE
    )
    assert graph.created[0]["entity_ids"] == []


async def test_a_retcon_without_both_facts_is_refused() -> None:
    graph = Graph()
    with pytest.raises(ValueError, match="two facts"):
        await _keeper(graph).commit_contradiction_resolution(  # type: ignore[arg-type]
            _resolution("retcon_older", ids=(OLD, None)), UNIVERSE
        )
    assert graph.updates == [] and graph.created == []


async def test_a_fact_of_another_world_is_never_retconned() -> None:
    graph = Graph()
    graph.facts[NEW]["universe_id"] = str(uuid4())
    with pytest.raises(ValueError, match="another world"):
        await _keeper(graph).commit_contradiction_resolution(_resolution("retcon_older"), UNIVERSE)  # type: ignore[arg-type]
    assert graph.updates == [] and graph.created == []


async def test_an_explanation_stands_when_a_fact_is_gone_but_a_retcon_does_not() -> None:
    graph = Graph()
    del graph.facts[NEW]
    await _keeper(graph).commit_contradiction_resolution(_resolution("explanation_fact"), UNIVERSE)  # type: ignore[arg-type]
    assert len(graph.created) == 1
    with pytest.raises(ValueError, match="no longer in this world"):
        await _keeper(graph).commit_contradiction_resolution(_resolution("retcon_older"), UNIVERSE)  # type: ignore[arg-type]


def test_timeline_conflicts_name_events_not_facts() -> None:
    """Event ids sent as fact ids made every resolution of a timeline conflict fail."""
    events = [
        {"id": "e1", "title": "Coronation", "start_time": "2026-05-01T00:00:00", "end_time": "2026-04-01T00:00:00"},
    ]
    found = PlotHookAgent()._timeline_contradictions(events, scope="universe")
    assert found
    for contradiction in found:
        assert (contradiction.fact_a_id, contradiction.fact_b_id) == (None, None)
        assert contradiction.event_a_id == "e1"


def _prep(name: str) -> dict[str, Any]:
    return {
        "proposal_id": str(uuid4()),
        "content": {"name": name, "entity_type": "character", "description": "A smuggler. Wants: the ledger."},
    }


async def test_an_accepted_prep_npc_becomes_a_canon_entity_of_the_world() -> None:
    graph = Graph()
    with patch("monitor_data.db.mongodb.get_mongodb_client", return_value=MagicMock()):
        await _keeper(graph).commit_reviewed_entity(_prep("Mara Quill"), UNIVERSE)  # type: ignore[arg-type]
    created = graph.entities[-1]
    assert (created["name"], created["universe_id"]) == ("Mara Quill", UNIVERSE)
    assert created["canon_level"] == "canon"
    assert created["is_archetype"] is False


async def test_a_prep_npc_the_world_already_has_is_not_created_again() -> None:
    graph = Graph()
    with patch("monitor_data.db.mongodb.get_mongodb_client", return_value=MagicMock()):
        await _keeper(graph).commit_reviewed_entity(_prep("the king"), UNIVERSE)  # type: ignore[arg-type]
    assert len(graph.entities) == 1


async def test_contradiction_detection_shows_statements_and_keeps_only_real_ids() -> None:
    """Facts carry ``statement``; the model was sent "No content" for every one."""
    from monitor_agents.plot_hooks import Contradiction, ContradictionListResponse

    agent = PlotHookAgent()
    facts = [graph_fact for graph_fact in Graph().facts.values()]

    async def call(tool: str, args: dict[str, Any]) -> Any:
        return facts if tool == "neo4j_list_facts" else {}

    agent.call_tool = call  # type: ignore[method-assign]
    sent: list[Any] = []

    async def llm(model: Any, messages: Any, **_: Any) -> Any:
        sent.append(messages)
        return ContradictionListResponse(
            contradictions=[
                Contradiction(fact_a="The king is dead", fact_b="The king greeted the party", explanation="x",
                              suggestion="y", fact_a_id=f"fact:{OLD}", fact_b_id="made-up"),
            ]
        )

    agent.call_llm_structured = llm  # type: ignore[method-assign]
    [found] = await agent.detect_contradictions(UNIVERSE)  # type: ignore[arg-type]

    prompt = sent[0][1]["content"]
    assert "The king is dead" in prompt and "No content" not in prompt
    assert f"[fact:{OLD}]" in prompt
    assert (found.fact_a_id, found.fact_b_id) == (OLD, None)
