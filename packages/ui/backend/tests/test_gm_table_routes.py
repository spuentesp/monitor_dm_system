"""Tests for the Phase 7 Part B /gm routes — prep-to-table, lookups, session log.

Each test asserts the cross-component wiring: the real callee (agent method or
data-layer tool) is invoked with the expected arguments. The LLM and the
databases are mocked; the request/response contract is exercised end to end
through the FastAPI app.

Run:
    uv run pytest packages/ui/backend/tests/test_gm_table_routes.py -q -p no:cacheprovider
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from monitor_agents.gm_table import (
    AdvanceOutcome,
    OffScreenSummary,
    PartyKnowledgeAnswer,
    PrepExtraction,
    PrepNpcItem,
    RulesAnswer,
    SessionLogExtraction,
    SessionLogStatement,
)
from monitor_data.schemas.base import ProposalType
from monitor_data.schemas.entities import EntityResponse
from monitor_data.schemas.gm_prep import (
    GmPrepBundleResponse,
    GmPrepNpc,
    GmPrepThread,
)
from monitor_data.schemas.stories import StoryLedgerEntry
from monitor_data.schemas.world_clock import (
    ClockAdvanceRecord,
    WorldClockDeadlineView,
    WorldClockResponse,
)
from monitor_ui.main import app

pytestmark = pytest.mark.usefixtures("local_auth_mode")

client = TestClient(app)


def _entity_response(entity_id, name="Mira"):
    return EntityResponse(
        id=entity_id,
        created_at=datetime.now(UTC),
        universe_id=uuid4(),
        name=name,
        entity_type="character",
        is_archetype=False,
        description="A thief with a debt.",
        properties={},
        state_tags=["friendly"],
        canon_level="canon",
        confidence=1.0,
        authority="gm",
    )


def _ledger_entry(story_id):
    return StoryLedgerEntry(
        entry_id=uuid4(),
        sequence=2,
        story_id=story_id,
        scene_id=uuid4(),
        summary="The party returned to Ironwatch and took back the key.",
        state_changes=[],
        open_questions=["What waits below the chapel?"],
        start_time=datetime.now(UTC),
        end_time=datetime.now(UTC),
        created_at=datetime.now(UTC),
    )


def _clock_response(universe_id, story_id, current_at: datetime | None = None):
    current = current_at or datetime(1012, 3, 4, 9, 0, tzinfo=UTC)
    return WorldClockResponse(
        universe_id=universe_id,
        story_id=story_id,
        current_at=current,
        display=current.isoformat(),
        advances=[
            ClockAdvanceRecord(
                from_at=datetime(1012, 3, 1, 9, 0, tzinfo=UTC),
                to_at=current,
                delta="+3 days",
                advanced_at=datetime(2026, 11, 10, tzinfo=UTC),
            )
        ],
        updated_at=current,
    )


# ---------------------------------------------------------------------------
# World clock (CF-11)
# ---------------------------------------------------------------------------


class TestWorldClockRoutes:
    def test_get_clock_miss_reports_not_found(self):
        with patch("monitor_ui.routers.gm_tools.mongodb_get_world_clock", return_value=None):
            resp = client.get(f"/api/gm/clock/{uuid4()}?universe_id={uuid4()}")

        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        assert body["clock"] is None

    def test_get_clock_returns_the_briefing_with_expected_query(self):
        universe_id = uuid4()
        story_id = uuid4()
        clock = _clock_response(universe_id, story_id)
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_get_world_clock",
            return_value=clock,
        ) as mock_get:
            resp = client.get(f"/api/gm/clock/{story_id}?universe_id={universe_id}")

        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is True
        # CF-7 briefing content: readout, advance time line, summary slot.
        assert body["clock"]["display"] == "1012-03-04T09:00:00+00:00"
        assert body["clock"]["advances"][0]["delta"] == "+3 days"
        assert body["clock"]["offscreen_summary"] == ""
        mock_get.assert_called_once()
        query = mock_get.call_args.args[0]
        assert query.universe_id == universe_id
        assert query.story_id == story_id

    def test_advance_delegates_persists_summary_and_stages_crossed_deadlines(self):
        universe_id = uuid4()
        story_id = uuid4()
        crossed_view = WorldClockDeadlineView(
            id="d-ritual",
            title="The ritual completes",
            due_at=datetime(1012, 3, 3, tzinfo=UTC),
            status="overdue",
        )
        outcome = AdvanceOutcome(
            clock=_clock_response(universe_id, story_id),
            changed=True,
            crossed=[crossed_view],
            due=[crossed_view],
            offscreen=OffScreenSummary(
                summary="The cult finished the rite beneath the chapel.",
                npc_activities=["Mara chanted through the night"],
            ),
        )
        proposal_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.mongodb_create_proposed_change") as mock_proposal,
            patch("monitor_ui.routers.gm_tools.mongodb_record_offscreen_summary") as mock_summary,
        ):
            mock_agent_cls.return_value.advance_and_summarize = AsyncMock(return_value=outcome)
            mock_proposal.return_value = SimpleNamespace(proposal_id=proposal_id)
            resp = client.post(
                "/api/gm/clock/advance",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "delta": "+3 days",
                },
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["changed"] is True
        assert body["clock"]["display"] == "1012-03-04T09:00:00+00:00"
        assert [d["title"] for d in body["crossed"]] == ["The ritual completes"]
        assert [d["title"] for d in body["due"]] == ["The ritual completes"]
        assert body["offscreen_summary"] == "The cult finished the rite beneath the chapel."
        assert body["npc_activities"] == ["Mara chanted through the night"]
        assert body["staged_proposal_ids"] == [str(proposal_id)]
        assert body["staging_errors"] == []

        mock_agent_cls.return_value.advance_and_summarize.assert_awaited_once_with(
            universe_id=universe_id,
            story_id=story_id,
            delta="+3 days",
            target_time=None,
        )
        # The off-screen summary is persisted onto the clock for the next prep.
        mock_summary.assert_called_once()
        record = mock_summary.call_args.args[0]
        assert record.story_id == story_id
        assert record.summary == "The cult finished the rite beneath the chapel."
        # The crossed deadline becomes ONE pending CF-8 proposal — MongoDB
        # staging only; no Neo4j write path exists in this route.
        mock_proposal.assert_called_once()
        proposal = mock_proposal.call_args.args[0]
        assert proposal.proposal_type == "world_clock_deadline"
        assert proposal.story_id == story_id
        assert "The ritual completes" in proposal.content["statement"]
        assert proposal.source.startswith(f"world_clock:{story_id}:d-ritual")

    def test_advance_without_crossed_deadlines_stages_nothing(self):
        universe_id = uuid4()
        story_id = uuid4()
        outcome = AdvanceOutcome(
            clock=_clock_response(universe_id, story_id),
            changed=True,
            crossed=[],
            due=[],
            offscreen=OffScreenSummary(summary="A quiet few days in town."),
        )
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.mongodb_create_proposed_change") as mock_proposal,
            patch("monitor_ui.routers.gm_tools.mongodb_record_offscreen_summary") as mock_summary,
        ):
            mock_agent_cls.return_value.advance_and_summarize = AsyncMock(return_value=outcome)
            resp = client.post(
                "/api/gm/clock/advance",
                json={"universe_id": str(universe_id), "story_id": str(story_id), "delta": "+1 day"},
            )

        assert resp.status_code == 200
        assert resp.json()["staged_proposal_ids"] == []
        mock_proposal.assert_not_called()
        mock_summary.assert_called_once()

    def test_idempotent_noop_neither_persists_nor_stages(self):
        universe_id = uuid4()
        story_id = uuid4()
        outcome = AdvanceOutcome(
            clock=_clock_response(universe_id, story_id),
            changed=False,
            offscreen=None,
        )
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.mongodb_create_proposed_change") as mock_proposal,
            patch("monitor_ui.routers.gm_tools.mongodb_record_offscreen_summary") as mock_summary,
        ):
            mock_agent_cls.return_value.advance_and_summarize = AsyncMock(return_value=outcome)
            resp = client.post(
                "/api/gm/clock/advance",
                json={"universe_id": str(universe_id), "story_id": str(story_id), "delta": "+3 days"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["changed"] is False
        assert body["offscreen_summary"] == ""
        mock_proposal.assert_not_called()
        mock_summary.assert_not_called()

    def test_advance_requires_exactly_one_mode(self):
        universe_id = str(uuid4())
        story_id = str(uuid4())
        # Neither delta nor target → 422 before any agent work.
        resp = client.post(
            "/api/gm/clock/advance",
            json={"universe_id": universe_id, "story_id": story_id},
        )
        assert resp.status_code == 422
        # Both → 422 as well.
        resp = client.post(
            "/api/gm/clock/advance",
            json={
                "universe_id": universe_id,
                "story_id": story_id,
                "delta": "+3 days",
                "target_time": "1012-03-04T09:00:00+00:00",
            },
        )
        assert resp.status_code == 422

    def test_advance_maps_tool_errors_to_422(self):
        universe_id = uuid4()
        story_id = uuid4()
        with patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls:
            mock_agent_cls.return_value.advance_and_summarize = AsyncMock(
                side_effect=ValueError("No world clock yet for this story"),
            )
            resp = client.post(
                "/api/gm/clock/advance",
                json={"universe_id": str(universe_id), "story_id": str(story_id), "delta": "+3 days"},
            )

        assert resp.status_code == 422
        assert "No world clock" in resp.json()["detail"]

    def test_deadline_upsert_delegates_with_expected_request(self):
        universe_id = uuid4()
        story_id = uuid4()
        clock = _clock_response(universe_id, story_id)
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_upsert_world_deadline",
            return_value=clock,
        ) as mock_up:
            resp = client.post(
                "/api/gm/clock/deadline",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "title": "The ransom is due",
                    "due_at": "1012-03-03T00:00:00+00:00",
                    "notes": "Baron Vasz demands the silver",
                },
            )

        assert resp.status_code == 200
        request = mock_up.call_args.args[0]
        assert request.title == "The ransom is due"
        assert request.due_at == datetime(1012, 3, 3, tzinfo=UTC)
        assert request.deadline_id is None

    def test_deadline_upsert_maps_missing_clock_to_422(self):
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_upsert_world_deadline",
            side_effect=ValueError("No world clock yet for this story"),
        ):
            resp = client.post(
                "/api/gm/clock/deadline",
                json={
                    "universe_id": str(uuid4()),
                    "story_id": str(uuid4()),
                    "title": "Too early",
                    "due_at": "1012-03-03T00:00:00+00:00",
                },
            )

        assert resp.status_code == 422
        assert "No world clock" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Task 2 — prep to table
# ---------------------------------------------------------------------------


class TestPrepRoutes:
    def test_prep_extract_delegates_with_expected_args(self):
        universe_id = uuid4()
        extraction = PrepExtraction(
            npcs=[PrepNpcItem(name="Mira", want="the key back")],
            notes_summary="A return to Ironwatch.",
        )
        with patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls:
            mock_agent_cls.return_value.extract_prep = AsyncMock(return_value=extraction)
            resp = client.post(
                "/api/gm/prep/extract",
                json={"universe_id": str(universe_id), "notes": "Mira wants the key back"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["npcs"][0]["name"] == "Mira"
        assert body["notes_summary"] == "A return to Ironwatch."
        mock_agent_cls.return_value.extract_prep.assert_awaited_once_with(
            universe_id=universe_id, notes="Mira wants the key back"
        )

    def test_prep_extract_rejects_empty_notes(self):
        resp = client.post(
            "/api/gm/prep/extract",
            json={"universe_id": str(uuid4()), "notes": ""},
        )
        assert resp.status_code == 422

    def test_prep_commit_writes_threads_stages_entities_and_saves_bundle(self):
        universe_id = uuid4()
        story_id = uuid4()
        thread_uuid = uuid4()
        proposal_ids = [uuid4(), uuid4()]
        bundle = GmPrepBundleResponse(
            universe_id=universe_id,
            story_id=story_id,
            npcs=[GmPrepNpc(name="Mira")],
            updated_at=datetime.now(UTC),
        )
        with (
            patch(
                "monitor_ui.routers.gm_tools.neo4j_create_plot_thread",
                return_value=SimpleNamespace(id=thread_uuid),
            ) as mock_thread,
            patch(
                "monitor_ui.routers.gm_tools.mongodb_create_proposed_change",
                side_effect=[SimpleNamespace(proposal_id=pid) for pid in proposal_ids],
            ) as mock_proposal,
            patch(
                "monitor_ui.routers.gm_tools.mongodb_upsert_gm_prep_bundle",
                return_value=bundle,
            ) as mock_bundle,
        ):
            resp = client.post(
                "/api/gm/prep/commit",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "npcs": [
                        {"name": "Mira", "want": "the key back"},
                        {"name": "The guild master", "existing_entity_id": str(uuid4())},
                    ],
                    "locations": [{"name": "The Sunken Chapel"}],
                    "threads": [{"title": "The sealed door", "description": "below"}],
                },
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["committed_thread_ids"] == [str(thread_uuid)]
        assert body["staged_proposal_ids"] == [str(pid) for pid in proposal_ids]
        assert body["staging_errors"] == []

        # Real callee 1: plot thread created with the reviewed thread's fields.
        plot_thread = mock_thread.call_args.args[0]
        assert str(plot_thread.story_id) == str(story_id)
        assert plot_thread.title == "The sealed door"
        assert plot_thread.gm_notes == "below"

        # Real callee 2: one ENTITY proposal per new NPC/location — the NPC
        # that already exists in canon is NOT staged again.
        assert mock_proposal.call_count == 2
        staged_names = set()
        for call in mock_proposal.call_args_list:
            create = call.args[0]
            assert create.change_type == ProposalType.ENTITY
            assert create.story_id == story_id
            staged_names.add(create.content["name"])
        assert staged_names == {"Mira", "The Sunken Chapel"}

        # Real callee 3: the bundle is saved with the committed thread id.
        upsert = mock_bundle.call_args.args[0]
        assert upsert.universe_id == universe_id
        assert upsert.story_id == story_id
        assert upsert.threads[0].thread_id == str(thread_uuid)

    def test_prep_commit_surfaces_staging_errors_without_losing_the_bundle(self):
        """One rejected staging must not lose the bundle — and must not be silent."""
        universe_id = uuid4()
        story_id = uuid4()
        bundle = GmPrepBundleResponse(universe_id=universe_id, story_id=story_id, updated_at=datetime.now(UTC))
        with (
            patch("monitor_ui.routers.gm_tools.mongodb_create_proposed_change", side_effect=RuntimeError("store down")),
            patch(
                "monitor_ui.routers.gm_tools.mongodb_upsert_gm_prep_bundle",
                return_value=bundle,
            ) as mock_bundle,
        ):
            resp = client.post(
                "/api/gm/prep/commit",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "npcs": [{"name": "The guild master"}],
                    "threads": [],
                },
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["staged_proposal_ids"] == []
        assert len(body["staging_errors"]) == 1
        assert "The guild master" in body["staging_errors"][0]
        assert mock_bundle.call_count == 1

    def test_prep_commit_bundle_save_failure_is_a_clean_500(self):
        universe_id = uuid4()
        story_id = uuid4()
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_upsert_gm_prep_bundle",
            side_effect=RuntimeError("store down"),
        ):
            resp = client.post(
                "/api/gm/prep/commit",
                json={"universe_id": str(universe_id), "story_id": str(story_id), "threads": []},
            )
        assert resp.status_code == 500

    def test_prep_get_reads_bundle_with_expected_args(self):
        universe_id = uuid4()
        bundle = GmPrepBundleResponse(
            universe_id=universe_id,
            story_id=None,
            threads=[GmPrepThread(title="The sealed door", thread_id="t-1")],
            updated_at=datetime.now(UTC),
        )
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_get_gm_prep_bundle",
            return_value=bundle,
        ) as mock_get:
            resp = client.get(f"/api/gm/prep/{universe_id}")

        assert resp.status_code == 200
        assert resp.json()["found"] is True
        assert resp.json()["bundle"]["threads"][0]["title"] == "The sealed door"
        mock_get.assert_called_once_with(universe_id, None)

    def test_prep_get_absent_bundle_reports_not_found(self):
        universe_id = uuid4()
        story_id = uuid4()
        with patch(
            "monitor_ui.routers.gm_tools.mongodb_get_gm_prep_bundle",
            return_value=None,
        ) as mock_get:
            resp = client.get(f"/api/gm/prep/{universe_id}", params={"story_id": str(story_id)})

        assert resp.status_code == 200
        assert resp.json() == {"found": False, "bundle": None}
        mock_get.assert_called_once_with(universe_id, story_id)


# ---------------------------------------------------------------------------
# Task 3 — at-the-table lookups
# ---------------------------------------------------------------------------


class TestNpcLookup:
    def test_dossier_resolves_by_name_and_gathers_context(self):
        universe_id = uuid4()
        entity_id = uuid4()
        entity = _entity_response(entity_id)
        with (
            patch(
                "monitor_ui.routers.gm_tools.neo4j_search_entities",
                return_value=[{"id": str(entity_id), "name": "Mira"}],
            ) as mock_search,
            patch("monitor_ui.routers.gm_tools.neo4j_get_entity", return_value=entity) as mock_get,
            patch(
                "monitor_ui.routers.gm_tools.neo4j_list_agendas",
                return_value=[{"id": "a-1", "owner_id": str(entity_id), "title": "Get the key back"}],
            ) as mock_agendas,
            patch(
                "monitor_ui.routers.gm_tools.neo4j_list_relationships",
                return_value=SimpleNamespace(relationships=[]),
            ),
            patch(
                "monitor_ui.routers.gm_tools.neo4j_list_facts",
                return_value=[],
            ) as mock_facts,
        ):
            resp = client.post(
                "/api/gm/lookup/npc",
                json={"universe_id": str(universe_id), "name": "Mira"},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is True
        assert body["entity"]["name"] == "Mira"
        assert body["agendas"] == [{"id": "a-1", "owner_id": str(entity_id), "title": "Get the key back"}]
        mock_search.assert_called_once_with(universe_id, "Mira")
        mock_get.assert_called_once_with(entity_id)
        mock_agendas.assert_called_once_with(universe_id, status=None)
        assert mock_facts.call_args.args[0].entity_id == entity_id
        assert mock_facts.call_args.args[0].universe_id == universe_id

    def test_unknown_name_reports_not_found(self):
        universe_id = uuid4()
        with patch("monitor_ui.routers.gm_tools.neo4j_search_entities", return_value=[]):
            resp = client.post(
                "/api/gm/lookup/npc",
                json={"universe_id": str(universe_id), "name": "Nobody"},
            )
        assert resp.status_code == 200
        assert resp.json()["found"] is False


class TestPartyKnowledgeLookup:
    def test_passes_party_member_ids_to_the_agent(self):
        universe_id = uuid4()
        party_id = uuid4()
        member_a, member_b = uuid4(), uuid4()
        with (
            patch(
                "monitor_ui.routers.gm_tools.neo4j_get_party",
                return_value=SimpleNamespace(
                    members=[
                        SimpleNamespace(entity_id=member_a),
                        SimpleNamespace(entity_id=member_b),
                    ]
                ),
            ) as mock_party,
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
        ):
            mock_agent_cls.return_value.party_knowledge = AsyncMock(
                return_value=PartyKnowledgeAnswer(topic="the cult", summary="They know the name.")
            )
            resp = client.post(
                "/api/gm/lookup/party-knowledge",
                json={
                    "universe_id": str(universe_id),
                    "party_id": str(party_id),
                    "topic": "the cult",
                },
            )

        assert resp.status_code == 200
        assert resp.json()["summary"] == "They know the name."
        mock_party.assert_called_once_with(party_id)
        mock_agent_cls.return_value.party_knowledge.assert_awaited_once_with(
            universe_id=universe_id,
            character_ids=[member_a, member_b],
            topic="the cult",
        )

    def test_requires_at_least_one_character(self):
        resp = client.post(
            "/api/gm/lookup/party-knowledge",
            json={"universe_id": str(uuid4()), "topic": "anything"},
        )
        assert resp.status_code == 422


class TestLastSessionLookup:
    def test_returns_ledger_entry_and_transcript_tail(self):
        universe_id = uuid4()
        story_id = uuid4()
        entry = _ledger_entry(story_id)
        clock = _clock_response(universe_id, story_id)
        with (
            patch(
                "monitor_ui.routers.gm_tools.mongodb_list_story_ledger_entries",
                return_value=[entry],
            ) as mock_ledger,
            patch(
                "monitor_ui.routers.gm_tools.mongodb_get_world_clock",
                return_value=clock,
            ),
            patch(
                "monitor_ui.routers.gm_tools.db_load_sessions",
                return_value=[
                    {"id": "s-old", "story_id": str(story_id), "updated_at": "2026-11-01", "title": "Session 1"},
                    {"id": "s-new", "story_id": str(story_id), "updated_at": "2026-11-08", "title": "Session 2"},
                ],
            ),
            patch(
                "monitor_ui.routers.gm_tools.db_load_messages",
                return_value=[{"role": "gm", "content": "The gate opens.", "timestamp": "t1"}],
            ) as mock_messages,
        ):
            resp = client.post(
                "/api/gm/lookup/last-session",
                json={"universe_id": str(universe_id), "story_id": str(story_id)},
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is True
        assert body["ledger_entry"]["summary"].startswith("The party returned")
        assert body["session_id"] == "s-new"
        assert body["transcript"] == [{"role": "gm", "content": "The gate opens.", "timestamp": "t1"}]
        # CF-2: the recap carries the world time and the advance time line.
        assert body["world_time"] == "1012-03-04T09:00:00+00:00"
        assert [a["delta"] for a in body["time_line"]] == ["+3 days"]
        mock_ledger.assert_called_once_with(story_id, limit=2)
        mock_messages.assert_called_once_with("s-new")

    def test_no_history_reports_not_found(self):
        universe_id = uuid4()
        story_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.mongodb_list_story_ledger_entries", return_value=[]),
            patch("monitor_ui.routers.gm_tools.mongodb_get_world_clock", return_value=None),
            patch("monitor_ui.routers.gm_tools.db_load_sessions", return_value=[]),
        ):
            resp = client.post(
                "/api/gm/lookup/last-session",
                json={"universe_id": str(universe_id), "story_id": str(story_id)},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        # No clock set yet → empty time line, never a failure.
        assert body["time_line"] == []
        assert body["world_time"] == ""


class TestImproviseLookup:
    def test_name_suggestion_delegates_to_light_agent(self):
        universe_id = uuid4()
        with patch("monitor_ui.routers.gm_tools.light_table_agent") as mock_light:
            agent = mock_light.return_value
            agent.suggest_names = AsyncMock(return_value=SimpleNamespace(names=["Tovin"], rationale="fits"))
            resp = client.post(
                "/api/gm/lookup/improvise",
                json={"universe_id": str(universe_id), "kind": "name", "context": "a dock warden"},
            )

        assert resp.status_code == 200
        assert resp.json() == {"kind": "name", "suggestions": ["Tovin"], "rationale": "fits"}
        agent.suggest_names.assert_awaited_once_with(universe_id=universe_id, context="a dock warden", count=3)

    def test_complication_suggestion_delegates_to_light_agent(self):
        universe_id = uuid4()
        story_id = uuid4()
        with patch("monitor_ui.routers.gm_tools.light_table_agent") as mock_light:
            agent = mock_light.return_value
            agent.suggest_complications = AsyncMock(
                return_value=SimpleNamespace(complications=["The door opens."], rationale="presses")
            )
            resp = client.post(
                "/api/gm/lookup/improvise",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "kind": "complication",
                    "context": "the party stalls",
                },
            )

        assert resp.status_code == 200
        assert resp.json()["suggestions"] == ["The door opens."]
        agent.suggest_complications.assert_awaited_once_with(
            universe_id=universe_id,
            context="the party stalls",
            count=3,
            story_id=story_id,
        )


class TestRulesLookup:
    def test_resolves_universe_binding_then_answers(self):
        universe_id = uuid4()
        system_id = uuid4()
        with (
            patch(
                "monitor_ui.routers.gm_tools.resolve_universe_system_binding",
                return_value={"system_id": str(system_id)},
            ) as mock_binding,
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
        ):
            mock_agent_cls.return_value.answer_rules = AsyncMock(
                return_value=RulesAnswer(answer="Roll Might.", source="Grappling", covered=True)
            )
            resp = client.post(
                "/api/gm/lookup/rules",
                json={"universe_id": str(universe_id), "question": "How does grappling work?"},
            )

        assert resp.status_code == 200
        assert resp.json()["source"] == "Grappling"
        mock_binding.assert_called_once_with(str(universe_id))
        mock_agent_cls.return_value.answer_rules.assert_awaited_once_with(
            system_id=system_id, question="How does grappling work?"
        )

    def test_requires_a_system(self):
        with patch(
            "monitor_ui.routers.gm_tools.resolve_universe_system_binding",
            return_value={"system_id": None},
        ):
            resp = client.post(
                "/api/gm/lookup/rules",
                json={"universe_id": str(uuid4()), "question": "Anything?"},
            )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Task 4 — after the session
# ---------------------------------------------------------------------------


class TestSessionLogPropose:
    def test_stages_proposals_and_flags_contradictions(self):
        universe_id = uuid4()
        story_id = uuid4()
        batch_statements = [
            SessionLogStatement(statement="the key is now with Mira", participants=["Mira"]),
            SessionLogStatement(statement="the docks burned", locations=["Ironwatch"]),
        ]
        proposal_ids = [uuid4(), uuid4()]
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.CanonKeeper") as mock_keeper_cls,
            patch(
                "monitor_ui.routers.gm_tools.mongodb_create_proposed_change",
                side_effect=[SimpleNamespace(proposal_id=pid) for pid in proposal_ids],
            ) as mock_proposal,
        ):
            mock_agent_cls.return_value.extract_session_log = AsyncMock(
                return_value=SessionLogExtraction(statements=batch_statements)
            )
            keeper = mock_keeper_cls.return_value
            keeper.check_live_entry = AsyncMock(
                side_effect=[
                    {"has_contradiction": True, "explanation": "Canon says the key is lost."},
                    {"has_contradiction": False, "explanation": ""},
                ]
            )
            keeper.implication_conflict_flags = AsyncMock(
                return_value=[
                    {
                        "statement": "the docks burned",
                        "explanation": "Canon implies the docks are under water.",
                        "severity": "high",
                    }
                ]
            )
            resp = client.post(
                "/api/gm/session-log/propose",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "log_text": "Mira took back the key. The docks burned.",
                },
            )

        assert resp.status_code == 200
        body = resp.json()
        assert len(body["items"]) == 2

        # Real callee 1: extraction agent invoked with the pasted log.
        mock_agent_cls.return_value.extract_session_log.assert_awaited_once_with(
            universe_id=universe_id, log_text="Mira took back the key. The docks burned."
        )
        # Real callee 2: direct check per statement.
        assert keeper.check_live_entry.await_count == 2
        keeper.check_live_entry.assert_any_await(universe_id=universe_id, entry_text="the key is now with Mira")
        # Real callee 3: G-9 implication check over the whole batch.
        keeper.implication_conflict_flags.assert_awaited_once_with(
            universe_id, ["the key is now with Mira", "the docks burned"]
        )
        # Real callee 4: one pending proposal per statement, flagged when needed.
        assert mock_proposal.call_count == 2
        creates = [c.args[0] for c in mock_proposal.call_args_list]
        assert creates[0].content["statement"] == "the key is now with Mira"
        assert creates[0].needs_review is True
        assert "key is lost" in (creates[0].review_reason or "")
        assert creates[1].needs_review is True
        assert creates[1].review_source == "gm_session_log_flags"
        assert creates[0].source.startswith("session_log:")
        assert creates[0].change_type == ProposalType.FACT

        # Response carries the flags back to the GM.
        assert body["items"][0]["flags"][0]["kind"] == "direct"
        assert body["items"][1]["flags"][0]["kind"] == "implication"
        assert body["items"][0]["proposal_id"] == str(proposal_ids[0])
        assert body["proposal_errors"] == []

    def test_clean_statements_are_staged_unflagged(self):
        universe_id = uuid4()
        story_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.CanonKeeper") as mock_keeper_cls,
            patch(
                "monitor_ui.routers.gm_tools.mongodb_create_proposed_change",
                return_value=SimpleNamespace(proposal_id=uuid4()),
            ) as mock_proposal,
        ):
            mock_agent_cls.return_value.extract_session_log = AsyncMock(
                return_value=SessionLogExtraction(statements=[SessionLogStatement(statement="the party camped")])
            )
            keeper = mock_keeper_cls.return_value
            keeper.check_live_entry = AsyncMock(return_value={"has_contradiction": False, "explanation": ""})
            keeper.implication_conflict_flags = AsyncMock(return_value=[])
            resp = client.post(
                "/api/gm/session-log/propose",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "log_text": "They camped.",
                },
            )

        assert resp.status_code == 200
        assert resp.json()["items"][0]["flags"] == []
        create = mock_proposal.call_args.args[0]
        assert create.needs_review is False
        assert create.review_source is None

    def test_check_failure_writes_nothing(self):
        """A failed contradiction check must not leave half-staged proposals."""
        universe_id = uuid4()
        story_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls,
            patch("monitor_ui.routers.gm_tools.CanonKeeper") as mock_keeper_cls,
            patch("monitor_ui.routers.gm_tools.mongodb_create_proposed_change") as mock_proposal,
        ):
            mock_agent_cls.return_value.extract_session_log = AsyncMock(
                return_value=SessionLogExtraction(statements=[SessionLogStatement(statement="the key is with Mira")])
            )
            mock_keeper_cls.return_value.check_live_entry = AsyncMock(side_effect=RuntimeError("canon store down"))
            resp = client.post(
                "/api/gm/session-log/propose",
                json={
                    "universe_id": str(universe_id),
                    "story_id": str(story_id),
                    "log_text": "Mira has the key.",
                },
            )

        assert resp.status_code == 500
        mock_proposal.assert_not_called()

    def test_requires_story_or_scene_context(self):
        """Proposals are story/scene-scoped — without either id, reject up front."""
        with patch("monitor_ui.routers.gm_tools.GmTableAgent") as mock_agent_cls:
            mock_agent_cls.return_value.extract_session_log = AsyncMock()
            resp = client.post(
                "/api/gm/session-log/propose",
                json={"universe_id": str(uuid4()), "log_text": "They camped."},
            )
        assert resp.status_code == 422
        mock_agent_cls.return_value.extract_session_log.assert_not_awaited()

    def test_rejects_empty_log(self):
        resp = client.post(
            "/api/gm/session-log/propose",
            json={"universe_id": str(uuid4()), "story_id": str(uuid4()), "log_text": ""},
        )
        assert resp.status_code == 422


class TestLookupLatencyLogging:
    """L4: every LLM-backed /gm/lookup call emits GM_LOOKUP_LATENCY and warns
    past the 30s G11 protocol budget (LATENCY_OPTIMIZATION_PLAN.md)."""

    def test_log_lookup_latency_emits_info_under_budget(self):
        import time as _time

        from monitor_ui.routers.gm_tools import _log_lookup_latency

        with patch("monitor_ui.routers.gm_tools.log") as mock_log:
            _log_lookup_latency("improvise:name", started=_time.perf_counter())
        mock_log.info.assert_called_once()
        args = mock_log.info.call_args.args
        assert args[0].startswith("GM_LOOKUP_LATENCY")
        assert args[1] == "improvise:name"
        mock_log.warning.assert_not_called()

    def test_log_lookup_latency_warns_over_budget(self):
        import time as _time

        from monitor_ui.routers.gm_tools import LOOKUP_LATENCY_BUDGET_S, _log_lookup_latency

        with patch("monitor_ui.routers.gm_tools.log") as mock_log:
            _log_lookup_latency("improvise:name", started=_time.perf_counter() - (LOOKUP_LATENCY_BUDGET_S + 5))
        mock_log.info.assert_called_once()
        mock_log.warning.assert_called_once()
        assert mock_log.warning.call_args.args[0].startswith("GM_LOOKUP_OVER_BUDGET")

    def test_improvise_endpoint_logs_latency(self):
        universe_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.light_table_agent") as mock_light,
            patch("monitor_ui.routers.gm_tools._log_lookup_latency") as mock_log_lat,
        ):
            agent = mock_light.return_value
            agent.suggest_names = AsyncMock(return_value=SimpleNamespace(names=["Tovin"], rationale="fits"))
            resp = client.post(
                "/api/gm/lookup/improvise",
                json={"universe_id": str(universe_id), "kind": "name", "context": "a dock warden"},
            )

        assert resp.status_code == 200
        mock_log_lat.assert_called_once()
        assert mock_log_lat.call_args.args[0] == "improvise:name"

    def test_improvise_endpoint_logs_latency_on_failure(self):
        universe_id = uuid4()
        with (
            patch("monitor_ui.routers.gm_tools.light_table_agent") as mock_light,
            patch("monitor_ui.routers.gm_tools._log_lookup_latency") as mock_log_lat,
        ):
            agent = mock_light.return_value
            agent.suggest_names = AsyncMock(side_effect=RuntimeError("provider down"))
            resp = client.post(
                "/api/gm/lookup/improvise",
                json={"universe_id": str(universe_id), "kind": "name", "context": "a dock warden"},
            )

        assert resp.status_code == 500
        mock_log_lat.assert_called_once()
