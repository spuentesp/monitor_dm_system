"""What play changes reaches the graph (P-8, DL-3, DL-14, CF-8)."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from monitor_agents.canonkeeper.agent import CanonKeeper
from monitor_agents.canonkeeper.world_changes import WORLD_CHANGE, entity_key, parse_changes, parse_world_change
from monitor_agents.gm_table import GmTableAgent
from monitor_agents.ingestion.capture_insights import CaptureInsightAgent
from monitor_agents.llm_registry import with_room_to_think
from monitor_agents.narrator.agent import Narrator
from monitor_agents.plot_hooks import PlotHookAgent
from monitor_agents.simulacrum.agent import SimulacrumAgent
from monitor_agents.utils.world_now import describe_world
from monitor_agents.world_architect.agent import WorldArchitect
from monitor_data.schemas.agent_responses import CanonKeeperDecision, CanonKeeperVerdict
from monitor_data.schemas.llm_config import LLMProviderType
from monitor_data.usage import QuotaExceededError

NAMES = {"Vera": "v", "Tomás Ferrán": "t", "Medallón": "m", "Guardia": "g", "Gremio": "r", "Plaza": "p", "Fragua": "f"}


class World:
    """The tools a world change uses, over a small in-memory graph."""

    def __init__(self, edges: list[tuple[str, str, str]] = ()) -> None:  # type: ignore[assignment]
        self.edges = {str(i): edge for i, edge in enumerate(edges)}
        self.tags: list[dict[str, Any]] = []
        self.facts: list[dict[str, Any]] = []
        self.fail: str | None = None

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        if tool == self.fail:
            return f"Error executing tool: {tool} failed"
        params = args.get("params") or {}
        if tool == "neo4j_list_entities":
            return {"entities": [{"id": i, "name": n} for n, i in NAMES.items()]}
        if tool == "neo4j_update_state_tags":
            self.tags.append(params)
        elif tool == "neo4j_list_relationships":
            return {
                "relationships": [
                    {"relationship_id": i, "from_entity_id": a, "rel_type": t, "to_entity_id": b}
                    for i, (a, t, b) in self.edges.items()
                    if params["entity_id"] in (a, b)
                ]
            }
        elif tool == "neo4j_delete_relationship":
            del self.edges[args["relationship_id"]]
        elif tool == "neo4j_create_relationship":
            self.edges[str(uuid4())] = (params["from_entity_id"], params["rel_type"], params["to_entity_id"])
        elif tool == "neo4j_create_fact":
            self.facts.append(params)
            return {"id": str(uuid4())}
        return {}


async def _commit(world: World, item: dict[str, Any]) -> None:
    keeper = CanonKeeper()
    keeper.call_tool = world.call  # type: ignore[method-assign]
    proposal = parse_world_change(item)
    assert proposal is not None
    proposal["content"]["evidence_refs"] = ["turn:1"]
    await keeper._commit_world_change(
        MagicMock(), "pid", {**proposal, "universe_id": str(uuid4())}, None, MagicMock(spec=CanonKeeperVerdict)
    )


def _link(source: str, kind: str, target: str, ended: bool = False) -> dict[str, Any]:
    return {"summary": "x", "relationship": {"from": source, "type": kind, "to": target, "ended": ended}}


def test_free_text_is_a_plain_fact_and_never_a_guess() -> None:
    parsed = parse_world_change({"type": "npc_death", "content": "Tomás Ferrán died"})
    assert parsed is not None
    assert parsed["content"] == {"statement": "Tomás Ferrán died", "entities": [], "state": None, "relationship": None}


@pytest.mark.parametrize("item", [{}, {"content": {}}, {"summary": "  "}])
def test_an_item_without_a_sentence_is_nothing(item: dict[str, Any]) -> None:
    assert parse_world_change(item) is None


def test_tags_and_types_outside_the_vocabulary_are_dropped() -> None:
    parsed = parse_world_change(
        {
            "summary": "x",
            "state": {"entity": "Vera", "add_tags": ["DEAD", "sparkly"]},
            "relationship": {"from": "Vera", "type": "ENVIES", "to": "Tomás Ferrán"},
        }
    )
    assert parsed is not None
    assert parsed["content"]["state"]["add_tags"] == ["dead"]
    assert parsed["content"]["relationship"] is None


def test_names_are_compared_without_case_or_article() -> None:
    assert entity_key("La Guardia de Brezal") == entity_key("guardia de brezal")
    assert entity_key("El") == "el"


def test_changes_are_read_from_text_around_the_array() -> None:
    assert [c["statement"] for c in parse_changes('Sure:\n[{"summary": "a"}, 3, {"summary": ""}]')] == ["a"]
    assert parse_changes("[oops") == [] and parse_changes(None) == []


@pytest.mark.asyncio
async def test_someone_shown_hurt_after_a_death_is_no_longer_dead() -> None:
    """A scene buried Lucía, then showed her crawling out wounded: she had both tags."""
    world = World()
    await _commit(world, {"summary": "Lucía is hurt", "state": {"entity": "tomás ferrán", "add_tags": ["wounded"]}})
    assert "dead" in world.tags[0]["remove_tags"]


@pytest.mark.asyncio
async def test_a_death_ends_being_alive_and_is_a_fact_with_evidence() -> None:
    world = World()
    await _commit(world, {"summary": "Tomás dies", "state": {"entity": "tomás ferrán", "add_tags": ["dead"]}})
    assert world.tags[0]["entity_id"] == "t" and world.tags[0]["add_tags"] == ["dead"]
    assert "alive" in world.tags[0]["remove_tags"]
    assert world.facts[0]["entity_ids"] == ["t"]
    assert world.facts[0]["properties"]["evidence_refs"] == ["turn:1"]


@pytest.mark.asyncio
async def test_a_thing_has_one_owner() -> None:
    world = World([("t", "OWNS", "m"), ("t", "OWNS", "f")])
    await _commit(world, _link("Vera", "OWNS", "el Medallón"))
    assert set(world.edges.values()) == {("v", "OWNS", "m"), ("t", "OWNS", "f")}


@pytest.mark.asyncio
async def test_a_thing_taken_by_a_stranger_leaves_its_owner() -> None:
    world = World([("t", "OWNS", "m")])
    await _commit(world, _link("a hooded figure", "OWNS", "Medallón"))
    assert not world.edges


@pytest.mark.asyncio
async def test_someone_is_in_one_place() -> None:
    world = World([("v", "LOCATED_IN", "p"), ("t", "LOCATED_IN", "p")])
    await _commit(world, _link("Vera", "LOCATED_IN", "Fragua"))
    assert set(world.edges.values()) == {("v", "LOCATED_IN", "f"), ("t", "LOCATED_IN", "p")}


@pytest.mark.asyncio
async def test_enemies_stop_being_allies_whichever_way_the_edge_points() -> None:
    world = World([("r", "ALLIED_WITH", "g")])
    await _commit(world, _link("Guardia", "HOSTILE_TO", "Gremio"))
    assert set(world.edges.values()) == {("g", "HOSTILE_TO", "r")}


@pytest.mark.asyncio
async def test_a_relationship_can_end_and_is_not_made_twice() -> None:
    world = World([("g", "ALLIED_WITH", "r")])
    await _commit(world, _link("Gremio", "ALLIED_WITH", "Guardia"))
    assert len(world.edges) == 1
    await _commit(world, _link("Gremio", "ALLIED_WITH", "Guardia", ended=True))
    assert not world.edges


@pytest.mark.asyncio
async def test_no_fact_claims_a_change_that_failed() -> None:
    world = World()
    world.fail = "neo4j_update_state_tags"
    with pytest.raises(Exception, match="neo4j_update_state_tags"):
        await _commit(world, {"summary": "x", "state": {"entity": "Vera", "add_tags": ["dead"]}})
    assert not world.facts


def _keeper(monkeypatch: pytest.MonkeyPatch, status: str = "pending") -> CanonKeeper:
    keeper = CanonKeeper()
    monkeypatch.setattr(keeper, "call_tool", AsyncMock(return_value={"status": status}))
    for name in ("_fetch_world_rules", "_fetch_protected_entities"):
        monkeypatch.setattr(keeper, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(keeper, "_record_verdict", AsyncMock())
    monkeypatch.setattr(keeper, "_commit_to_neo4j", AsyncMock())
    return keeper


def _accepted(**_: Any) -> CanonKeeperVerdict:
    return CanonKeeperVerdict(proposal_id=uuid4(), decision=CanonKeeperDecision.ACCEPTED, reasoning="it happened in play", confidence=1)


def _fact() -> dict[str, Any]:
    return {"proposal_id": str(uuid4()), "proposal_type": "fact", "content": {"statement": "x"}}


def _change() -> dict[str, Any]:
    return {"proposal_id": str(uuid4()), "proposal_type": WORLD_CHANGE, "content": {"statement": "x"}}


@pytest.mark.asyncio
async def test_one_change_that_fails_does_not_lose_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = _keeper(monkeypatch)
    monkeypatch.setattr(keeper, "_evaluate_single", AsyncMock(side_effect=[RuntimeError("boom"), _accepted()]))
    with patch("monitor_agents.canonkeeper.agent.RoleplayErrorRecorder.record", AsyncMock()) as record:
        verdicts = await keeper.evaluate_proposals(uuid4(), [_fact(), _fact()])
    assert len(verdicts) == 1
    record.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_exhausted_quota_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = _keeper(monkeypatch)
    error = QuotaExceededError.__new__(QuotaExceededError)
    monkeypatch.setattr(keeper, "_evaluate_single", AsyncMock(side_effect=error))
    with pytest.raises(QuotaExceededError):
        await keeper.evaluate_proposals(uuid4(), [_fact()])


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["accepted", "rejected"])
async def test_what_the_gm_decided_is_not_decided_again(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    keeper = _keeper(monkeypatch, status)
    evaluate = AsyncMock()
    monkeypatch.setattr(keeper, "_evaluate_single", evaluate)
    assert await keeper.evaluate_proposals(uuid4(), [_change()]) == []
    evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_what_was_narrated_is_accepted_without_a_debate(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = _keeper(monkeypatch)
    monkeypatch.setattr(keeper, "_fetch_canon_axioms", AsyncMock(return_value=[]))
    monkeypatch.setattr(keeper, "_evaluate_single", AsyncMock(side_effect=AssertionError("no debate")))
    monkeypatch.setattr(keeper, "_policy_check", MagicMock(side_effect=AssertionError("no rules to check")))
    changes = [{**_change(), "universe_id": str(uuid4())} for _ in range(3)]
    verdicts = await keeper.evaluate_proposals(uuid4(), changes)
    assert [v.decision for v in verdicts] == [CanonKeeperDecision.ACCEPTED] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("found", "decision"), [("YES", "rejected"), ("NO", "accepted")])
async def test_only_a_rule_of_the_world_stops_a_change(
    monkeypatch: pytest.MonkeyPatch, found: str, decision: str
) -> None:
    keeper = _keeper(monkeypatch)
    monkeypatch.setattr(keeper, "_fetch_canon_axioms", AsyncMock(return_value=[{"statement": "The dead stay dead"}]))
    check = MagicMock(return_value=MagicMock(violation_found=found, violation_detail="they came back"))
    monkeypatch.setattr(keeper, "_policy_check", check)
    (verdict,) = await keeper.evaluate_proposals(uuid4(), [{**_change(), "universe_id": str(uuid4())}])
    assert verdict.decision.value == decision
    assert "The dead stay dead" in check.call_args.kwargs["world_rules"]


@pytest.mark.asyncio
async def test_the_live_check_knows_who_is_dead_and_that_this_is_new(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = CanonKeeper()
    monkeypatch.setattr(keeper, "_fetch_canon_facts", AsyncMock(return_value=[]))
    monkeypatch.setattr(keeper, "_fetch_canon_axioms", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        keeper, "call_tool", AsyncMock(return_value=[{"name": "Tomás", "state_tags": ["dead"]}, {"name": "Inés"}])
    )
    verify = AsyncMock(return_value={})
    monkeypatch.setattr(keeper, "verify_fact", verify)
    await keeper.check_live_entry(uuid4(), "Tomás sells a sword")
    entry, context = verify.await_args.args
    assert entry == "Tomás sells a sword"
    assert context[0] == "Fact: Right now, Tomás is dead."
    assert "just happened" in context[-1]


@pytest.mark.asyncio
async def test_nobody_moves_the_players_character_between_scenes(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    council = SimulacrumAgent()
    monkeypatch.setattr(council, "call_tool", AsyncMock(return_value=[{"id": "a", "is_player": True}]))
    monkeypatch.setattr(council, "_opportunist", MagicMock(side_effect=AssertionError("played the player")))
    assert await council.run_world_tick(uuid4(), datetime.now(UTC), []) == []


@pytest.mark.asyncio
async def test_someone_already_in_the_world_is_not_created_again(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = CanonKeeper()
    call = AsyncMock(return_value={"entities": [{"id": str(uuid4()), "name": "Tomás Ferrán"}]})
    monkeypatch.setattr(keeper, "call_tool", call)
    payload = {"name": "tomás ferrán", "entity_type": "character", "is_archetype": False}
    proposal = {"universe_id": str(uuid4()), "payload": payload}
    await keeper._commit_entity(MagicMock(), "pid", proposal, None, _accepted())
    assert [c.args[0] for c in call.await_args_list] == ["neo4j_list_entities"]


def test_a_built_world_has_particular_people_and_links() -> None:
    items = [
        {"type": "entity", "name": "Tomás", "entity_type": "character"},
        {"type": "entity", "name": "Orco", "entity_type": "concept", "is_archetype": True},
        {
            "type": "lore_fact",
            "statement": "Tomás owns it",
            "entity_names": ["Tomás"],
            "relationship": {"from": "Tomás", "type": "OWNS", "to": "Medallón"},
        },
        {"type": "lore_fact", "statement": "It rains", "relationship": None},
    ]
    person, kind, linked, plain = WorldArchitect()._parse_proposals(json.dumps(items), uuid4())
    assert person["payload"]["is_archetype"] is False and kind["payload"]["is_archetype"] is True
    assert linked["proposal_type"] == WORLD_CHANGE and linked["content"]["relationship"]["type"] == "OWNS"
    assert linked["content"]["evidence_refs"]
    assert plain["proposal_type"] == "fact"


def test_minimax_has_room_to_think_and_the_others_keep_their_limit() -> None:
    assert with_room_to_think(LLMProviderType.MINIMAX, {"max_tokens": 512})["max_tokens"] == 16896
    assert with_room_to_think(LLMProviderType.MINIMAX, {})["max_tokens"] == 20480
    assert with_room_to_think(LLMProviderType.MINIMAX, {"max_tokens": 32768})["max_tokens"] == 32768
    assert with_room_to_think(LLMProviderType.MINIMAX, {})["output_config"] == {"effort": "low"}
    saved = {"output_config": {"effort": "high"}}
    assert with_room_to_think(LLMProviderType.MINIMAX, saved)["output_config"] == {"effort": "high"}
    assert with_room_to_think(LLMProviderType.OPENAI, {"max_tokens": 512}) == {"max_tokens": 512}


def test_a_malformed_report_keeps_its_changes() -> None:
    """One stray quote used to discard every change of the turn."""
    raw = '[{"summary": "Vera takes the "Medallón" now", "relationship": null}, {"summary": "It burns"}]'
    assert len(parse_changes(raw)) == 2
    assert len(Narrator._parse_proposed_changes(raw)) == 2


@pytest.mark.asyncio
async def test_gm_tools_ask_only_for_the_threads_of_their_world(monkeypatch: pytest.MonkeyPatch) -> None:
    """They used to ask for every active thread, of every user."""
    asked: list[dict[str, Any]] = []

    async def call(tool: str, args: dict[str, Any]) -> Any:
        if tool == "neo4j_list_plot_threads":
            asked.append(args["params"])
        return [] if tool == "neo4j_list_facts" else {}

    universe, story = uuid4(), uuid4()
    hooks, table, capture = PlotHookAgent(), GmTableAgent(), CaptureInsightAgent()
    for agent in (hooks, table, capture):
        monkeypatch.setattr(agent, "call_tool", call)
        monkeypatch.setattr(agent, "call_llm_structured", AsyncMock(side_effect=RuntimeError("no model")))
    for work in (
        hooks.suggest_hooks(universe),
        hooks.generate_session_prep(universe, story),
        hooks.generate_handout(universe, "rumor"),
        table.suggest_complications(universe, "a chase"),
        capture.analyze_entry(universe, "They rest"),
    ):
        try:
            await work
        except Exception:  # noqa: BLE001, S110  # only what was asked for matters here
            pass
    assert len(asked) >= 5
    for params in asked:
        assert params.get("universe_id") == str(universe) or params.get("story_id") == str(story)


@pytest.mark.asyncio
async def test_session_prep_lists_what_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = PlotHookAgent()

    async def call(tool: str, args: dict[str, Any]) -> Any:
        if tool == "neo4j_list_facts":
            assert "universe_id" in args["filters"]
            return [{"statement": "Tomás died", "canon_level": "canon"}]
        return {}

    monkeypatch.setattr(agent, "call_tool", call)
    monkeypatch.setattr(agent, "suggest_hooks", AsyncMock(return_value=[]))
    monkeypatch.setattr(agent, "_estimate_encounter", AsyncMock(return_value=None))
    prep = await agent.generate_session_prep(uuid4(), uuid4())
    assert prep.world_state_changes == ["Tomás died"]


def test_the_world_is_described_with_its_dead_and_its_player() -> None:
    rows = [
        {"name": "Tomás", "entity_type": "character", "state_tags": ["dead"], "owner": None, "location": "Plaza"},
        {"name": "Vera", "entity_type": "character", "state_tags": [], "is_player": True},
        {"name": "Medallón", "entity_type": "object", "state_tags": [], "owner": "Vera"},
    ]
    assert describe_world(rows) == (
        "Tomás (character; dead; in Plaza) | Vera (character; the player's character) | Medallón (object; owned by Vera)"
    )


@pytest.mark.asyncio
async def test_the_council_plans_with_the_world_as_it_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to plan around a man who had just been killed."""
    from contextlib import nullcontext
    from datetime import UTC, datetime

    async def call(tool: str, args: dict[str, Any]) -> Any:
        if tool == "neo4j_world_now":
            return [{"name": "Tomás", "entity_type": "character", "state_tags": ["dead"]}]
        return [{"id": "a", "title": "Keep Tomás alive", "owner_name": "Lucía"}]

    monkeypatch.setattr("monitor_agents.simulacrum.agent.dspy_context_for", lambda *a, **k: nullcontext())
    council = SimulacrumAgent()
    monkeypatch.setattr(council, "call_tool", call)
    voices = {name: MagicMock() for name in ("_opportunist", "_realist", "_reconciler")}
    voices["_reconciler"].return_value = MagicMock(clock_tick=1, change_type="clock_advance", summary="s")
    for name, voice in voices.items():
        monkeypatch.setattr(council, name, voice)

    assert await council.run_world_tick(uuid4(), datetime.now(UTC), [])
    for voice in voices.values():
        assert voice.call_args.kwargs["world_state"] == "Tomás (character; dead)"


@pytest.mark.asyncio
@pytest.mark.parametrize(("clash", "written"), [(True, 0), (False, 1)])
async def test_an_offscreen_move_that_clashes_is_not_canon(
    monkeypatch: pytest.MonkeyPatch, clash: bool, written: int
) -> None:
    from datetime import UTC, datetime

    from monitor_agents.story import agent as story_agent

    move = {
        "change_type": "mechanic",
        "summary": "s",
        "content": {"owner_name": "Lucía", "move_details": "Tomás testifies"},
    }
    keeper = MagicMock(create_fact=AsyncMock(), check_live_entry=AsyncMock(return_value={"has_contradiction": clash}))
    monkeypatch.setattr(
        story_agent, "get_agent_factory", lambda: MagicMock(create_canonkeeper=lambda: keeper)
    )
    # The real reader answers with dicts, and the same fact can come in both reads.
    read = AsyncMock(return_value=[{"id": "f1", "statement": "Tomás died"}])
    monkeypatch.setattr("monitor_agents.utils.db_readers.run_sync_read", read)
    monkeypatch.setattr("monitor_data.tools.neo4j_tools.entities.neo4j_tick_agendas", lambda _: [])
    tick = AsyncMock(return_value=[move, {**move, "change_type": "create_fact"}])
    monkeypatch.setattr(SimulacrumAgent, "run_world_tick", tick)
    state = MagicMock(
        universe_id=uuid4(), in_game_time=datetime.now(UTC), last_scene_duration_minutes=5, world_ticks=0
    )
    await story_agent.StoryAgent().simulate_world_advance(state)
    assert tick.await_args.kwargs["recent_high_impact_events"] == [{"id": "f1", "statement": "Tomás died"}]
    assert keeper.check_live_entry.await_args.args[1] == "Lucía: Tomás testifies"
    assert keeper.create_fact.await_count == written


@pytest.mark.asyncio
async def test_the_note_about_time_is_not_canon_when_the_model_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    keeper = CanonKeeper()
    monkeypatch.setattr(keeper, "_fetch_canon_facts", AsyncMock(return_value=[{"statement": "Inés leads"}]))
    monkeypatch.setattr(keeper, "_fetch_canon_axioms", AsyncMock(return_value=[]))
    monkeypatch.setattr(keeper, "_world_now_facts", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "monitor_agents.canonkeeper.verification.ContradictionModule",
        lambda: MagicMock(forward=MagicMock(side_effect=RuntimeError("down"))),
    )
    result = await keeper.check_live_entry(uuid4(), "Just after that she does not speak")
    assert result["has_contradiction"] is False


@pytest.mark.asyncio
async def test_the_session_log_keeps_when_and_how_a_claim_happened(monkeypatch: pytest.MonkeyPatch) -> None:
    """'Tomás opened his smithy this morning, alive and well' became 'Tomás owns his smithy'."""
    agent = GmTableAgent()
    monkeypatch.setattr(agent, "call_tool", AsyncMock(return_value=[]))
    ask = AsyncMock(return_value=MagicMock(statements=[]))
    monkeypatch.setattr(agent, "call_llm_structured", ask)
    await agent.extract_session_log(universe_id=uuid4(), log_text="Tomás abrió su herrería esta mañana")
    system = ask.await_args.args[1][0]["content"]
    assert "never soften a claim" in system and "language of the log" in system
