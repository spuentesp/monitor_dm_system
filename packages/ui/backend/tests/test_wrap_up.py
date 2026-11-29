"""Tests for POST /api/chat/{session_id}/wrap-up — P1.3 guided end-of-session
wrap-up digest, and the P1.4 persisted recap artifacts it writes.

The endpoint is gm_assistant-only: it canonizes the open scene (when the
phase isn't already ``scene_ended``), builds the digest from RecapAgent +
the canon queue + PlotHookAgent (all mocked here), and persists
``recap_text``/``wrapped_up_at`` onto the session doc. After wrap-up,
GET /recap serves the persisted artifact without re-calling RecapAgent.
"""

from __future__ import annotations

import pytest

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from monitor_agents.plot_hooks import SessionPrep
from monitor_data.schemas.base import Authority, ProposalStatus, ProposalType
from monitor_data.schemas.proposed_changes import (
    ProposedChangeListResponse,
    ProposedChangeResponse,
)

from monitor_ui.main import app

pytestmark = pytest.mark.usefixtures("local_auth_mode")


client = TestClient(app)

BASE = "/api/chat"


def _make_recording(session_id: str | None = None, **overrides) -> dict:
    now = datetime.now(UTC).isoformat()
    sid = session_id or str(uuid4())
    session = {
        "id": sid,
        "title": "Table log",
        "mode": "gm_assistant",
        "universe_id": str(uuid4()),
        "world_id": None,
        "scene_id": str(uuid4()),
        "story_id": str(uuid4()),
        "phase": "active_play",
        "tone": "dramatic",
        "chat_mode": "ic",
        "created_at": now,
        "updated_at": now,
    }
    session.update(overrides)
    return session


def _proposal(status: ProposalStatus, label: str) -> ProposedChangeResponse:
    now = datetime.now(UTC)
    return ProposedChangeResponse(
        proposal_id=uuid4(),
        story_id=uuid4(),
        change_type=ProposalType.FACT,
        content={"description": label},
        confidence=0.9,
        authority=Authority.GM,
        proposer="gm_assistant",
        status=status,
        created_at=now,
        updated_at=now,
    )


def _canon_list() -> ProposedChangeListResponse:
    items = [
        _proposal(ProposalStatus.ACCEPTED, "Mira pocketed the chapel key"),
        _proposal(ProposalStatus.ACCEPTED, "The sealed door is beneath the chapel"),
        _proposal(ProposalStatus.REJECTED, "The king greeted the party"),
        _proposal(ProposalStatus.PENDING, "The cult meets at dawn"),
    ]
    return ProposedChangeListResponse(proposed_changes=items, total=len(items), limit=1000, offset=0)


RECAP_TEXT = "The party found the sealed door beneath the chapel and Mira took the key."

PREP = SessionPrep(
    recap="Recent scenes recap",
    open_threads=["The sealed door", "The missing key"],
    hooks=[],
    npc_reminders=["Mira"],
    world_state_changes=[],
)


def _patch_agents(mock_list_changes):
    """Patch RecapAgent, PlotHookAgent, the canon-queue read, and run_end_scene."""
    recap_cls = patch("monitor_agents.recap.agent.RecapAgent")
    prep_cls = patch("monitor_agents.plot_hooks.PlotHookAgent")
    end_scene = patch(
        "monitor_ui.routers.chat._run_end_scene",
        new=AsyncMock(return_value=("Scene ended.", {"type": "end_scene"})),
    )
    changes = patch(
        "monitor_ui.routers.chat.mongodb_list_proposed_changes",
        new=MagicMock(return_value=mock_list_changes),
    )
    return recap_cls, prep_cls, end_scene, changes


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_unknown_session_404(_msgs, _sessions, _save):
    resp = client.post(f"{BASE}/{uuid4()}/wrap-up")
    assert resp.status_code == 404


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_non_gm_assistant_409(_msgs, _sessions, _save):
    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid, mode="autonomous_gm")
    _msgs[sid] = []

    resp = client.post(f"{BASE}/{sid}/wrap-up")
    assert resp.status_code == 409
    assert "gm_assistant" in resp.json()["detail"]


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_happy_path(_msgs, _sessions, _save):
    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid, phase="active_play")
    _msgs[sid] = []

    recap_cls, prep_cls, end_scene, changes = _patch_agents(_canon_list())
    with recap_cls as MockRecap, prep_cls as MockPrep, end_scene as mock_end, changes:
        MockRecap.return_value.generate_recap = AsyncMock(return_value=RECAP_TEXT)
        MockPrep.return_value.generate_session_prep = AsyncMock(return_value=PREP)

        resp = client.post(f"{BASE}/{sid}/wrap-up")

    assert resp.status_code == 200
    body = resp.json()
    assert body["recap"] == RECAP_TEXT
    assert body["accepted"] == 2
    assert body["rejected"] == 1
    assert body["pending"] == 1
    assert len(body["canon_items"]) == 4
    labels = {item["label"] for item in body["canon_items"]}
    assert "Mira pocketed the chapel key" in labels
    statuses = {item["status"] for item in body["canon_items"]}
    assert statuses == {"accepted", "rejected", "pending"}
    assert body["open_threads"] == ["The sealed door", "The missing key"]
    assert body["next_prep"]["npc_reminders"] == ["Mira"]

    # Phase wasn't scene_ended -> scene canonization ran first.
    mock_end.assert_awaited_once()

    # P1.4 — artifacts persisted onto the session doc.
    session = _sessions[sid]
    assert session["recap_text"] == RECAP_TEXT
    assert session["wrapped_up_at"]
    _save.assert_called()


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_skips_end_scene_when_already_scene_ended(_msgs, _sessions, _save):
    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid, phase="scene_ended")
    _msgs[sid] = []

    recap_cls, prep_cls, end_scene, changes = _patch_agents(_canon_list())
    with recap_cls as MockRecap, prep_cls as MockPrep, end_scene as mock_end, changes:
        MockRecap.return_value.generate_recap = AsyncMock(return_value=RECAP_TEXT)
        MockPrep.return_value.generate_session_prep = AsyncMock(return_value=PREP)

        resp = client.post(f"{BASE}/{sid}/wrap-up")

    assert resp.status_code == 200
    mock_end.assert_not_awaited()


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_recap_returns_persisted_text_without_recap_agent(_msgs, _sessions, _save):
    """P1.4 read path: a wrapped-up session serves its stored recap."""
    sid = str(uuid4())
    wrapped = datetime.now(UTC).isoformat()
    _sessions[sid] = _make_recording(sid, phase="scene_ended", recap_text=RECAP_TEXT, wrapped_up_at=wrapped)
    _msgs[sid] = []

    with patch("monitor_agents.recap.agent.RecapAgent") as MockRecap:
        resp = client.get(f"{BASE}/{sid}/recap")

    assert resp.status_code == 200
    body = resp.json()
    assert body["recap"] == RECAP_TEXT
    assert body["persisted"] is True
    MockRecap.assert_not_called()


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_recap_still_generates_for_fresh_session(_msgs, _sessions, _save):
    """Sessions without a persisted recap keep the live RecapAgent path."""
    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid)
    _msgs[sid] = []

    with patch("monitor_agents.recap.agent.RecapAgent") as MockRecap:
        MockRecap.return_value.generate_recap = AsyncMock(return_value=RECAP_TEXT)
        resp = client.get(f"{BASE}/{sid}/recap")

    assert resp.status_code == 200
    body = resp.json()
    assert body["recap"] == RECAP_TEXT
    assert "persisted" not in body
    MockRecap.return_value.generate_recap.assert_awaited_once()


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_steps_run_concurrently(_msgs, _sessions, _save):
    """L3: recap + prep teaser + canon tally + arc recap are independent, so
    wrap-up gathers them instead of running them serially. If they were
    serial, the in-flight counter would never exceed 1."""
    import asyncio

    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid, phase="scene_ended")
    _msgs[sid] = []

    in_flight = 0
    max_in_flight = 0

    async def _busy(result):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return result

    async def _recap(*args, **kw):
        return await _busy(RECAP_TEXT)

    async def _arc(*args, **kw):
        return await _busy(None)

    async def _prep(*args, **kw):
        return await _busy(PREP)

    recap_cls, prep_cls, end_scene, changes = _patch_agents(_canon_list())
    with recap_cls as MockRecap, prep_cls as MockPrep, end_scene, changes:
        MockRecap.return_value.generate_recap = AsyncMock(side_effect=_recap)
        MockRecap.return_value.generate_arc_recap = AsyncMock(side_effect=_arc)
        MockPrep.return_value.generate_session_prep = AsyncMock(side_effect=_prep)

        resp = client.post(f"{BASE}/{sid}/wrap-up")

    assert resp.status_code == 200
    assert max_in_flight >= 2, "wrap-up steps did not overlap — they ran serially"
    body = resp.json()
    assert body["recap"] == RECAP_TEXT
    assert body["open_threads"] == ["The sealed door", "The missing key"]


@patch("monitor_ui.routers.chat._db_save_session")
@patch("monitor_ui.routers.chat._SESSIONS", new_callable=dict)
@patch("monitor_ui.routers.chat._MESSAGES", new_callable=dict)
def test_wrap_up_one_step_failing_does_not_fail_the_others(_msgs, _sessions, _save):
    """Each gathered step keeps its own fallback: a recap failure still
    returns 200 with the fallback text and the prep/canon results intact."""
    sid = str(uuid4())
    _sessions[sid] = _make_recording(sid, phase="scene_ended")
    _msgs[sid] = []

    recap_cls, prep_cls, end_scene, changes = _patch_agents(_canon_list())
    with recap_cls as MockRecap, prep_cls as MockPrep, end_scene, changes:
        MockRecap.return_value.generate_recap = AsyncMock(side_effect=RuntimeError("provider down"))
        MockRecap.return_value.generate_arc_recap = AsyncMock(side_effect=RuntimeError("provider down"))
        MockPrep.return_value.generate_session_prep = AsyncMock(return_value=PREP)

        resp = client.post(f"{BASE}/{sid}/wrap-up")

    assert resp.status_code == 200
    body = resp.json()
    assert body["recap"] == "I couldn't gather the story threads right now."
    assert body["accepted"] == 2
    assert body["open_threads"] == ["The sealed door", "The missing key"]
