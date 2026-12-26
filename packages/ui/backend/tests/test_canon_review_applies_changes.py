"""CF-8, step 6 — an accepted change is written to the world by CanonKeeper."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from monitor_agents.canonkeeper.agent import CanonKeeper
from monitor_ui.main import app
from monitor_ui.routers import canon_review
from tests.behavior._hermetic_stack import HermeticStack

from test_canon_review_g08 import _pending_proposal, _stub_check, hermetic  # noqa: F401

client = TestClient(app)
pytestmark = pytest.mark.usefixtures("local_auth_mode")


@pytest.fixture
def applied(hermetic: HermeticStack, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:  # noqa: F811
    _stub_check(monkeypatch, [])
    apply = AsyncMock()
    monkeypatch.setattr(CanonKeeper, "commit_reviewed_change", apply)
    return apply


def _queued(stack: HermeticStack, universe_id: Any, proposal_type: str | None) -> str:
    proposal_id = _pending_proposal(stack, universe_id=universe_id)
    stack.collection("proposed_changes").update_one(
        {"proposal_id": proposal_id}, {"$set": {"proposal_type": proposal_type}}
    )
    return proposal_id


def _accept(proposal_id: str) -> Any:
    return client.post(f"/api/canon-review/{proposal_id}/accept", params={"reason": "It happened"})


def _status(stack: HermeticStack, proposal_id: str) -> str:
    return str(stack.collection("proposed_changes").find_one({"proposal_id": proposal_id})["status"])


@pytest.mark.parametrize("kind", ["world_change", "session_log_fact", "capture_candidate_fact", "world_clock_deadline"])
def test_an_accepted_change_reaches_its_world(hermetic: HermeticStack, applied: AsyncMock, kind: str) -> None:  # noqa: F811
    universe_id = uuid4()
    proposal_id = _queued(hermetic, universe_id, kind)
    response = _accept(proposal_id)
    assert response.status_code == 200, response.text
    proposal, universe = applied.await_args.args
    assert (proposal["proposal_id"], universe) == (proposal_id, universe_id)
    assert _status(hermetic, proposal_id) == "accepted"


def test_a_change_that_fails_stays_pending(hermetic: HermeticStack, applied: AsyncMock) -> None:  # noqa: F811
    applied.side_effect = RuntimeError("graph down")
    proposal_id = _queued(hermetic, uuid4(), "session_log_fact")
    assert _accept(proposal_id).status_code == 503
    assert _status(hermetic, proposal_id) == "pending"


def test_a_change_without_a_world_stays_pending(
    hermetic: HermeticStack, applied: AsyncMock, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    for name in ("_universe_of_scene", "_universe_of_story"):
        monkeypatch.setattr(canon_review, name, AsyncMock(return_value=None))
    proposal_id = _queued(hermetic, uuid4(), "session_log_fact")
    assert _accept(proposal_id).status_code == 409
    assert _status(hermetic, proposal_id) == "pending"
    applied.assert_not_awaited()


def test_proposals_with_their_own_commit_are_left_to_it(hermetic: HermeticStack, applied: AsyncMock) -> None:  # noqa: F811
    assert _accept(_queued(hermetic, uuid4(), "create_axiom")).status_code == 200
    applied.assert_not_awaited()


@pytest.mark.parametrize(
    ("kind", "method"),
    [
        ("prep_tonight", "commit_reviewed_entity"),
        ("contradiction_resolution", "commit_contradiction_resolution"),
    ],
)
def test_prep_and_resolutions_reach_the_world_through_their_own_commit(
    hermetic: HermeticStack, applied: AsyncMock, monkeypatch: pytest.MonkeyPatch, kind: str, method: str  # noqa: F811
) -> None:
    """CF-5, CF-7: accepting prep's NPCs or a resolution used to change nothing."""
    own = AsyncMock()
    monkeypatch.setattr(CanonKeeper, method, own)
    universe_id = uuid4()
    proposal_id = _queued(hermetic, universe_id, kind)

    response = _accept(proposal_id)

    assert response.status_code == 200, response.text
    proposal, universe = own.await_args.args
    assert (proposal["proposal_id"], universe) == (proposal_id, universe_id)
    applied.assert_not_awaited()
    assert _status(hermetic, proposal_id) == "accepted"


def test_a_resolution_the_world_no_longer_supports_stays_pending(
    hermetic: HermeticStack, applied: AsyncMock, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setattr(
        CanonKeeper,
        "commit_contradiction_resolution",
        AsyncMock(side_effect=ValueError("A fact of this contradiction is no longer in this world")),
    )
    proposal_id = _queued(hermetic, uuid4(), "contradiction_resolution")
    response = _accept(proposal_id)
    assert response.status_code == 409
    assert "no longer in this world" in response.json()["detail"]
    assert _status(hermetic, proposal_id) == "pending"
