"""SYS-6: the active mode is per user, not one process-wide value.

Found by scripts/live_leak_sweep.py: user B's GET /api/modes/active returned
the world, character and tone user A had just set.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from monitor_ui.auth import Principal
from monitor_ui.routers import modes
from monitor_ui.routers.modes_schemas import SetActiveMode


def _principal() -> Principal:
    return Principal(user_id=uuid4(), is_admin=False, via="session")


@pytest.fixture(autouse=True)
def _fresh_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(modes, "_ACTIVE_BY_USER", {})


async def test_one_users_choice_is_not_another_users_active_mode() -> None:
    alice, bob = _principal(), _principal()
    await modes.set_active_mode(
        SetActiveMode(
            mode_id="gm_assistant",
            world_id="alice-world",
            character_id="alice-hero",
            tone="grim",
            context_depth="deep",
        ),
        principal=alice,
    )

    bobs = await modes.get_active_mode(principal=bob)
    assert bobs.world_id is None
    assert bobs.character_id is None
    assert bobs.mode_id == "autonomous_gm"

    alices = await modes.get_active_mode(principal=alice)
    assert alices.world_id == "alice-world"
    assert alices.tone == "grim"


async def test_a_new_user_starts_from_the_defaults_after_others_changed_theirs() -> None:
    alice = _principal()
    await modes.set_active_mode(
        SetActiveMode(mode_id="world_architect", tone="comedic"), principal=alice
    )
    fresh = await modes.get_active_mode(principal=_principal())
    assert fresh.mode_id == "autonomous_gm"
    assert fresh.tone == "dramatic"
