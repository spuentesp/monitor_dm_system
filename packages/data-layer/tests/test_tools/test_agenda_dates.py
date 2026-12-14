"""Agendas can be sent as JSON (M-36, CF-3)."""

from __future__ import annotations

import json
from unittest.mock import Mock, patch
from uuid import uuid4

from monitor_data.tools.neo4j_tools import neo4j_list_agendas
from neo4j.time import DateTime
from pydantic import TypeAdapter


@patch("monitor_data.tools.neo4j_tools.agendas.get_neo4j_client")
def test_the_dates_of_an_agenda_can_be_sent(mock_get_client: Mock) -> None:
    """The lookup of any NPC with an agenda used to answer 500."""
    stored = {"id": "a", "title": "Revenge", "created_at": DateTime(2026, 12, 14), "updated_at": DateTime(2026, 12, 14)}
    mock_get_client.return_value.execute_read.return_value = [{"agenda": stored}]

    agendas = neo4j_list_agendas(uuid4())

    sent = json.loads(TypeAdapter(list[dict]).dump_json(agendas))
    assert sent[0]["title"] == "Revenge"
    assert sent[0]["created_at"].startswith("2026-12-14")
