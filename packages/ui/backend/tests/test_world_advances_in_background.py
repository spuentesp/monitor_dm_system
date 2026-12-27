"""Ending a scene gives the recap at once; the world moves after, and the next turn waits (M-36, P-1)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from monitor_ui.routers import chat_loops
from monitor_ui.routers.chat_loops import _SCENE_LOOPS, _WORLD_ADVANCES, await_world_advance, run_end_scene, world_status


@pytest.fixture
def world() -> Iterator[dict[str, Any]]:
    """A story loop whose world move waits until the test lets it go."""
    gate = asyncio.Event()
    state: dict[str, Any] = {"gate": gate, "next": str(uuid.uuid4()), "calls": 0, "fail": None}

    async def advance(**_: Any) -> dict[str, Any]:
        state["calls"] += 1
        await gate.wait()
        if state["fail"]:
            raise state["fail"]
        return {"current_scene_id": state["next"]}

    with (
        patch.object(chat_loops, "_AGENTS_AVAILABLE", True),
        patch.object(chat_loops, "_DB_READERS_AVAILABLE", True),
        patch.object(chat_loops, "StoryLoop") as story_loop_cls,
        patch.object(chat_loops, "run_sync_read", new_callable=AsyncMock),
        patch.object(chat_loops, "_generate_scene_summary", AsyncMock(return_value="Huyeron de la taberna.")),
        patch("monitor_data.tools.mongodb_tools.mongodb_forget_stale_memories", MagicMock(return_value=0)),
    ):
        story_loop_cls.return_value.complete_current_scene = AsyncMock(side_effect=advance)
        _SCENE_LOOPS["s1"] = (("sig",), AsyncMock())
        yield state
    _SCENE_LOOPS.pop("s1", None)
    task = _WORLD_ADVANCES.pop("s1", None)
    if task is not None:
        task.cancel()


def _session() -> dict[str, Any]:
    return {"scene_id": str(uuid.uuid4()), "story_id": str(uuid.uuid4()), "universe_id": str(uuid.uuid4())}


async def _end(session: dict[str, Any], save: MagicMock) -> tuple[str, dict[str, Any]]:
    return await run_end_scene(
        "s1",
        session,
        sessions={"s1": session},
        messages={},
        db_save_session=save,
        db_load_messages=MagicMock(),
        bootstrap_story_scene=MagicMock(),
        background=True,
    )


@pytest.mark.asyncio
async def test_the_recap_comes_before_the_world_has_moved(world: dict[str, Any]) -> None:
    session, save = _session(), MagicMock()
    ended = session["scene_id"]

    narrative, meta = await asyncio.wait_for(_end(session, save), timeout=5)

    assert narrative == "Huyeron de la taberna."  # in the player's language, not a fixed English notice
    assert meta["scene_status"] == "completed" and meta["world_status"] == "advancing"
    assert world_status("s1", session)["status"] == "advancing"
    assert session["scene_id"] == ended  # no next scene until the world has moved

    world["gate"].set()
    await asyncio.wait_for(await_world_advance("s1", session, save), timeout=5)

    assert world_status("s1", session)["status"] == "ready"
    assert session["scene_id"] == world["next"] and session["phase"] == "active_play"
    assert save.call_args.args[0]["world_status"] == "ready"


@pytest.mark.asyncio
async def test_the_next_turn_waits_for_the_world(world: dict[str, Any]) -> None:
    session = _session()
    await _end(session, MagicMock())
    waiting = asyncio.create_task(await_world_advance("s1", session, MagicMock()))
    await asyncio.sleep(0.05)
    assert not waiting.done()
    world["gate"].set()
    await asyncio.wait_for(waiting, timeout=5)
    assert session["scene_id"] == world["next"]


@pytest.mark.asyncio
async def test_a_move_lost_to_a_restart_is_made_before_the_next_turn(world: dict[str, Any]) -> None:
    session = {**_session(), "world_status": "advancing", "phase": "scene_ended"}
    world["gate"].set()
    await asyncio.wait_for(await_world_advance("s1", session, MagicMock()), timeout=5)
    assert world["calls"] == 1
    assert session["world_status"] == "ready" and session["scene_id"] == world["next"]


@pytest.mark.asyncio
async def test_a_failed_move_is_shown_and_does_not_open_a_scene(world: dict[str, Any]) -> None:
    session = _session()
    ended = session["scene_id"]
    world["fail"] = RuntimeError("model down")
    await _end(session, MagicMock())
    world["gate"].set()
    await asyncio.wait_for(await_world_advance("s1", session, MagicMock()), timeout=5)
    status = world_status("s1", session)
    assert status["status"] == "failed" and "model down" in status["error"]
    assert session["scene_id"] == ended
