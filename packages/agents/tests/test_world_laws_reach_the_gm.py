"""A world's laws reach the GM on every turn, however many facts it has (P-8, I-4).

Live, a book's curfew was lost: the GM got the 8 newest canon facts and kept
the last 20 established facts, and a book world has 30-40 facts while its
laws are axioms that a knowledge search did not find.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from monitor_agents.loops.scene_loop import WORLD_LAWS, WORLD_LORE, SceneState, load_context


def _stored_scene(universe):  # type: ignore[no-untyped-def]
    scene = SimpleNamespace(universe_id=universe, temporal_mode="present", time_ref=None)
    return patch("monitor_agents.utils.db_readers.mongodb_get_scene", return_value=scene)


CURFEW = "Está prohibido encender fuego al aire libre después de la campana del Faro Negro."


@pytest.mark.asyncio
async def test_a_book_worlds_laws_reach_the_gm_behind_forty_facts() -> None:
    universe = uuid4()
    context = {
        "entities": [],
        "memories": [],
        "turns": [],
        "summary": "",
        "facts": [{"statement": f"Hecho {i} del libro."} for i in range(40)],
    }
    axioms = [SimpleNamespace(statement=CURFEW), SimpleNamespace(statement="La moneda son las escamas de cobre.")]
    prior = [f"Hecho previo {i}." for i in range(30)]
    with (
        patch("monitor_agents.context_assembly.agent.ContextAssembly.assemble", new=AsyncMock(return_value=context)),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_axioms", return_value=axioms) as listed,
        patch("monitor_data.tools.neo4j_tools.neo4j_list_facts", return_value=[]),
        patch("monitor_agents.loops.scene_loop._world_now", new=AsyncMock(return_value="")),
        _stored_scene(universe),
    ):
        state = SceneState(scene_id=uuid4(), story_id=uuid4(), universe_id=universe, established_facts=prior)
        result = await load_context(state)

    filters = listed.call_args.args[0]
    assert (filters.universe_id, filters.canon_level) == (universe, "canon")
    laws = [f for f in result["established_facts"][-20:] if f.startswith(WORLD_LAWS)]
    assert len(laws) == 1 and CURFEW in laws[0]


@pytest.mark.asyncio
async def test_the_laws_are_not_repeated_turn_after_turn() -> None:
    old = f"{WORLD_LAWS}: an older copy"
    with (
        patch(
            "monitor_agents.context_assembly.agent.ContextAssembly.assemble",
            new=AsyncMock(return_value={"entities": [], "memories": [], "turns": [], "summary": ""}),
        ),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_axioms", return_value=[SimpleNamespace(statement=CURFEW)]),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_facts", return_value=[]),
        patch("monitor_agents.loops.scene_loop._world_now", new=AsyncMock(return_value="")),
        _stored_scene(universe := uuid4()),
    ):
        state = SceneState(scene_id=uuid4(), story_id=uuid4(), universe_id=universe, established_facts=[old])
        result = await load_context(state)

    laws = [f for f in result["established_facts"] if f.startswith(WORLD_LAWS)]
    assert len(laws) == 1 and CURFEW in laws[0]


@pytest.mark.asyncio
async def test_the_world_now_line_says_the_dead_cannot_be_met() -> None:
    """A GM asked where to find a dead man said he "takes no visitors today" (P-8, DL-14)."""
    from monitor_agents.loops import scene_loop

    async def rows(_fn: Any, _uid: Any) -> list[dict[str, Any]]:
        return [{"name": "Tomás Ferrán", "entity_type": "character", "state_tags": ["dead"]}]

    with patch("monitor_agents.utils.db_readers.run_sync_read", rows):
        line = await scene_loop._world_now(uuid4())
    assert line.startswith(scene_loop.WORLD_NOW)
    assert "Tomás Ferrán (character; dead)" in line
    assert "a character marked dead is dead, cannot be met or spoken with" in line


class _Fact:
    """A stored fact as the fact listing returns it."""

    def __init__(self, statement: str, **extra: Any) -> None:
        self.row = {"id": str(extra.pop("id", uuid4())), "statement": statement, "status": "active", **extra}

    def model_dump(self, mode: str = "python") -> dict[str, Any]:
        return dict(self.row)


COIN = "La moneda de Puerto Ceniza son las escamas de cobre."


@pytest.mark.asyncio
async def test_a_law_the_book_stored_as_a_fact_reaches_the_gm() -> None:
    """Live, the analyzer kept the curfew as an axiom in one run and as a fact in another (P-8, I-4).

    Only axioms reached the GM with the 8 newest canon facts, so the GM let a
    fire burn after the bell, and named a coin the book never had.
    """
    universe = uuid4()
    context = {
        "entities": [],
        "memories": [],
        "turns": [],
        "summary": "",
        "facts": [{"statement": f"Hecho {i} del libro."} for i in range(40)],
    }
    book = [_Fact(CURFEW), _Fact(COIN), *[_Fact(f"Hecho {i} del libro.") for i in range(38)]]
    with (
        patch("monitor_agents.context_assembly.agent.ContextAssembly.assemble", new=AsyncMock(return_value=context)),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_axioms", return_value=[]),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_facts", return_value=book) as listed,
        patch("monitor_agents.loops.scene_loop._world_now", new=AsyncMock(return_value="")),
        _stored_scene(universe),
    ):
        prior = [f"Hecho previo {i}." for i in range(30)]
        state = SceneState(scene_id=uuid4(), story_id=uuid4(), universe_id=universe, established_facts=prior)
        result = await load_context(state)

    filters = listed.call_args.args[0]
    assert (filters.universe_id, filters.canon_level, filters.authority) == (universe, "canon", "source")
    lore = [f for f in result["established_facts"][-20:] if f.startswith(WORLD_LORE)]
    assert len(lore) == 1 and CURFEW in lore[0] and COIN in lore[0]


@pytest.mark.asyncio
async def test_what_play_replaced_in_the_book_does_not_reach_the_gm() -> None:
    """After Iria takes the dagger, the GM is not told Odila always carries it (P-8, DL-14)."""
    old = _Fact("Odila Marn lleva siempre la Daga de Sal.")
    new = _Fact("Odila Marn ya no tiene la Daga de Sal.", replaces=old.row["id"])
    with (
        patch(
            "monitor_agents.context_assembly.agent.ContextAssembly.assemble",
            new=AsyncMock(return_value={"entities": [], "memories": [], "turns": [], "summary": ""}),
        ),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_axioms", return_value=[]),
        patch("monitor_data.tools.neo4j_tools.neo4j_list_facts", return_value=[new, old]),
        patch("monitor_agents.loops.scene_loop._world_now", new=AsyncMock(return_value="")),
        _stored_scene(universe := uuid4()),
    ):
        state = SceneState(
            scene_id=uuid4(), story_id=uuid4(), universe_id=universe, established_facts=[f"{WORLD_LORE}: older"]
        )
        result = await load_context(state)

    lore = [f for f in result["established_facts"] if f.startswith(WORLD_LORE)]
    assert len(lore) == 1
    assert "ya no tiene" in lore[0] and "lleva siempre" not in lore[0]
