"""The scene recap is written while the world moves, not after it (M-36)."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from monitor_ui.routers.chat_loops import _SCENE_LOOPS, run_end_scene


@pytest.mark.asyncio
@patch("monitor_ui.routers.chat_loops._AGENTS_AVAILABLE", True)
@patch("monitor_ui.routers.chat_loops._DB_READERS_AVAILABLE", True)
async def test_the_recap_and_the_world_advance_run_together() -> None:
    session = {"scene_id": str(uuid.uuid4()), "story_id": str(uuid.uuid4()), "universe_id": str(uuid.uuid4())}
    recap_started = asyncio.Event()
    next_scene = str(uuid.uuid4())

    async def advance(**_: Any) -> dict[str, Any]:
        # Run one after the other, this would wait forever for the recap.
        await asyncio.wait_for(recap_started.wait(), timeout=5)
        return {"current_scene_id": next_scene}

    async def recap(*_: Any) -> str:
        recap_started.set()
        return "They fled the burning tavern."

    _SCENE_LOOPS["s1"] = (("sig",), AsyncMock())
    try:
        with (
            patch("monitor_ui.routers.chat_loops.StoryLoop") as story_loop_cls,
            patch("monitor_ui.routers.chat_loops.run_sync_read", new_callable=AsyncMock),
            patch("monitor_ui.routers.chat_loops._generate_scene_summary", side_effect=recap),
            patch("monitor_data.tools.mongodb_tools.mongodb_forget_stale_memories", MagicMock(return_value=0)),
        ):
            story_loop_cls.return_value.complete_current_scene = AsyncMock(side_effect=advance)
            _, metadata = await run_end_scene(
                "s1",
                session,
                sessions={"s1": session},
                messages={},
                db_save_session=MagicMock(),
                db_load_messages=MagicMock(),
                bootstrap_story_scene=MagicMock(),
            )
    finally:
        _SCENE_LOOPS.pop("s1", None)

    assert metadata["type"] == "end_scene", metadata
    assert metadata["scene_summary"] == "They fled the burning tavern."
    assert metadata["next_scene_id"] == next_scene
    assert session["last_scene_summary"] == "They fled the burning tavern."
