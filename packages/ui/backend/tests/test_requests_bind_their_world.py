"""A request about a world binds it, so its agents write in that world's language (P-8)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

from monitor_agents.utils import world_language as wl
from monitor_ui import ownership
from monitor_ui.routers import chat


def test_reading_a_session_binds_its_world() -> None:
    uid = str(uuid4())
    wl._known[uid] = "Spanish"
    store = chat._SessionStore()
    store["s1"] = {"universe_id": uid}

    async def request() -> str:
        store.get("s1")
        return await asyncio.to_thread(wl.language_for)

    try:
        assert asyncio.run(request()) == "Spanish"
    finally:
        wl._known.pop(uid, None)


def test_the_owner_check_binds_the_world_it_allowed(monkeypatch) -> None:
    uid = str(uuid4())
    wl._known[uid] = "Spanish"
    monkeypatch.setattr(ownership, "_is_local_mode", lambda _p: True)

    async def request() -> str:
        await ownership.require_universe_owner(None, SimpleNamespace(user_id="u"), uid)  # type: ignore[arg-type]
        return await asyncio.to_thread(wl.language_for)

    try:
        assert asyncio.run(request()) == "Spanish"
    finally:
        wl._known.pop(uid, None)
