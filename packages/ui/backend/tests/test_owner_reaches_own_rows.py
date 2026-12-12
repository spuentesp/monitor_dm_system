"""An ownership check must admit the owner. These refused everyone, and the
fakes used elsewhere returned the rows the checks wrongly expected (SYS-6)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import monitor_ui.ownership as own

pytestmark = pytest.mark.unit


def _mongo(monkeypatch, name: str, doc: dict) -> None:
    """A store that matches on the query, as Mongo does."""

    def find_one(query, *_):
        return doc if all(doc.get(k) == v for k, v in query.items()) else None

    client = MagicMock()
    client.get_collection.side_effect = lambda n: MagicMock(find_one=find_one if n == name else lambda *_: None)
    monkeypatch.setattr("monitor_data.db.mongodb.get_mongodb_client", lambda: client)


def test_a_scene_resolves_without_a_graph_node(monkeypatch):
    scene, universe = str(uuid4()), str(uuid4())
    graph = MagicMock()
    graph.execute_read.return_value = []
    monkeypatch.setattr("monitor_data.db.neo4j.get_neo4j_client", lambda: graph)
    _mongo(monkeypatch, "scenes", {"scene_id": scene, "universe_id": universe})
    assert asyncio.run(own._universe_of_scene(scene)) == universe
    assert asyncio.run(own._universe_of_scene(uuid4())) is None


def test_a_sheet_is_found_by_the_field_it_is_stored_under(monkeypatch):
    sheet, entity = str(uuid4()), str(uuid4())
    _mongo(monkeypatch, "character_sheets", {"sheet_id": sheet, "entity_id": entity})
    check = AsyncMock()
    monkeypatch.setattr(own, "require_entity_owner", check)
    principal = own.Principal(user_id=uuid4(), is_admin=False, via="session")
    asyncio.run(own.require_sheet_owner(MagicMock(), principal, sheet))
    assert check.await_args.args[2] == entity


def test_a_relationship_is_the_edge_its_tools_number(monkeypatch):
    graph = MagicMock()
    graph.execute_read.return_value = [{"fid": "a", "tid": "b"}]
    monkeypatch.setattr("monitor_data.db.neo4j.get_neo4j_client", lambda: graph)
    check = AsyncMock()
    monkeypatch.setattr(own, "require_entities_owner", check)
    principal = own.Principal(user_id=uuid4(), is_admin=False, via="session")
    asyncio.run(own.require_relationship_owner(MagicMock(), principal, "42"))
    query, params = graph.execute_read.call_args.args
    assert "id(r) = $id" in query and params == {"id": 42}
    assert check.await_args.args[2] == ["a", "b"]
    for bad in ("abc", "-1", "9" * 30):
        with pytest.raises(own.HTTPException) as refused:
            asyncio.run(own.require_relationship_owner(MagicMock(), principal, bad))
        assert refused.value.status_code == 404
