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


# -- Listings called with no filter at all: they answered with every user's rows.


def _run_list(monkeypatch, module, name, call, owned_worlds):
    """Run a list handler as an enforced user; returns the filter it queried with."""
    seen = MagicMock(return_value=[])
    monkeypatch.setattr(module, name, seen)
    principal = own.Principal(user_id=uuid4(), is_admin=False, via="session")
    db = MagicMock(worlds_list=AsyncMock(return_value=[{"id": w} for w in owned_worlds]))
    asyncio.run(call(principal, db))
    return seen.call_args.args[0]


def test_visual_identities_are_listed_for_their_owner_only(monkeypatch):
    from monitor_ui.routers import image_assets

    world, card = str(uuid4()), str(uuid4())
    cards = MagicMock()
    cards.find.return_value = [{"id": card}]
    monkeypatch.setattr(own, "_characters_collection", lambda: cards)
    params = _run_list(
        monkeypatch,
        image_assets,
        "mongodb_list_visual_identities",
        lambda p, db: image_assets.list_visual_identities(limit=50, offset=0, principal=p, db=db),
        [world],
    )
    assert [str(u) for u in params.owned_universe_ids] == [world]
    assert params.owned_character_ids == [card]
    assert "owner_id" in cards.find.call_args.args[0]


def test_character_sheets_are_listed_for_their_owner_only(monkeypatch):
    from monitor_data.tools.mongodb_tools import character_sheets
    from monitor_ui.routers import entities

    entity = str(uuid4())
    graph = MagicMock()
    graph.execute_read.return_value = [{"id": entity}]
    monkeypatch.setattr("monitor_data.db.neo4j.get_neo4j_client", lambda: graph)
    params = _run_list(
        monkeypatch,
        character_sheets,
        "mongodb_list_character_sheets",
        lambda p, db: entities.list_character_sheets(principal=p, db=db),
        ["w1"],
    )
    assert [str(e) for e in params.entity_ids] == [entity]
    assert graph.execute_read.call_args.args[1] == {"owned": ["w1"]}


def test_owning_nothing_lists_nothing(monkeypatch):
    """An empty scope is a scope: it must never read as "no filter"."""
    from monitor_data.schemas.character_sheets import CharacterSheetFilter
    from monitor_data.schemas.visual_identity import VisualIdentityFilter
    from monitor_data.tools.mongodb_tools import character_sheets, visual_identities

    client = MagicMock()
    rows = client.__getitem__.return_value
    rows.count_documents.return_value = 0
    monkeypatch.setattr(character_sheets, "get_mongodb_client", lambda: client)
    monkeypatch.setattr(visual_identities, "get_mongodb_client", lambda: client)
    character_sheets.mongodb_list_character_sheets(CharacterSheetFilter(entity_ids=[]))
    assert rows.find.call_args.args[0] == {"$and": [{"entity_id": {"$in": []}}]}
    visual_identities.mongodb_list_visual_identities(VisualIdentityFilter(owned_universe_ids=[], owned_character_ids=[]))
    assert client.get_collection.return_value.find.call_args.args[0] == {
        "$or": [{"universe_id": {"$in": []}}, {"character_id": {"$in": []}}]
    }


def test_random_table_entries_can_be_edited(monkeypatch):
    from monitor_ui.routers import random_tables

    monkeypatch.setattr(random_tables, "mongodb_get_random_table", lambda _: MagicMock(universe_id=uuid4()))
    monkeypatch.setattr(random_tables, "require_universe_owner", AsyncMock())
    update = MagicMock()
    monkeypatch.setattr(random_tables, "mongodb_update_random_table", update)
    body = random_tables.RandomTableUpdateRequest(entries=[{"min_roll": 1, "max_roll": 20, "value": "wolf"}])
    asyncio.run(random_tables.update_random_table(str(uuid4()), body, principal=MagicMock(), db=MagicMock()))
    assert update.call_args.args[1].entries[0].value == "wolf"
