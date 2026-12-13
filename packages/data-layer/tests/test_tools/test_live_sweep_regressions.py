"""Failures the live sweeps of 2026-12-12 found: each of these tools raised on
every real call while its mocked tests passed (DL-2, DL-6, DL-17, DL-20)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from monitor_data.schemas.entities import EntityFilter
from monitor_data.schemas.entity_templates import EntityTemplateUpdate
from monitor_data.schemas.knowledge_packs import KnowledgePackCreate, KnowledgePackStatus, KnowledgePackType
from monitor_data.tools.mongodb_tools import knowledge_packs as kp
from monitor_data.tools.mongodb_tools import templates
from monitor_data.tools.neo4j_tools import entities, parties, stories

pytestmark = pytest.mark.unit


def _pack_store() -> tuple[MagicMock, MagicMock]:
    """A client whose insert stamps ``_id`` on the document, as pymongo does."""
    collection = MagicMock()
    collection.insert_one.side_effect = lambda doc: doc.setdefault("_id", "oid")
    client = MagicMock()
    client.get_collection.return_value = collection
    return client, collection


class Neo4jDateTime:
    """Like neo4j.time.DateTime: not a datetime until ``to_native`` is called."""

    def to_native(self) -> datetime:
        return datetime(2026, 12, 12, tzinfo=UTC)


def test_relationship_properties_are_stored_as_json() -> None:
    """Neo4j refuses a map as a property value, even an empty one."""
    client = MagicMock()
    client.execute_read.return_value = [{"aid": "a", "bid": "b"}]
    with patch.object(entities, "get_neo4j_client", return_value=client):
        entities.neo4j_create_character_relationship(uuid4(), uuid4(), "KNOWS", {"since": "youth"})
    props = client.execute_write.call_args.args[1]["props"]
    assert json.loads(props) == {"since": "youth"}


def test_listing_entities_skips_saved_templates() -> None:
    """A template node has no canon_level, and one of them broke the whole list."""
    client = MagicMock()
    client.execute_read.side_effect = [[{"total": 0}], []]
    with patch.object(entities, "get_neo4j_client", return_value=client):
        entities.neo4j_list_entities(EntityFilter(universe_id=uuid4()))
    for call in client.execute_read.call_args_list:
        assert "NOT e:EntityTemplate" in call.args[0]


def test_a_saved_template_is_not_an_entity_node() -> None:
    client = MagicMock()
    client.execute_write.return_value = [{"id": "t"}]
    with patch("monitor_data.db.neo4j.get_neo4j_client", return_value=client):
        entities.neo4j_save_template("entity", "Goblin Grunt")
    assert ":EntityTemplate:Entity" not in client.execute_write.call_args.args[0]


def test_party_reads_native_neo4j_datetimes() -> None:
    client = MagicMock()
    stamp = Neo4jDateTime()
    party = {
        "id": str(uuid4()),
        "story_id": str(uuid4()),
        "name": "The Lanterns",
        "status": "traveling",
        "created_at": stamp,
        "updated_at": stamp,
    }
    client.execute_read.return_value = [{"p": party, "members": [], "active_pc_id": None, "location_id": None}]
    with patch.object(parties, "get_neo4j_client", return_value=client):
        loaded = parties.neo4j_get_party(uuid4())
    assert loaded is not None and loaded.created_at == stamp.to_native()


def test_plot_thread_reads_native_neo4j_datetimes() -> None:
    client = MagicMock()
    stamp = Neo4jDateTime()
    thread = {
        "id": str(uuid4()),
        "story_id": str(uuid4()),
        "title": "The missing heir",
        "thread_type": "main",
        "status": "open",
        "priority": "main",
        "urgency": "medium",
        "payoff_status": "setup_only",
        "player_interest_level": 0.5,
        "gm_importance": 0.5,
        "created_at": stamp,
        "updated_at": stamp,
    }
    row = {
        "t": thread,
        "scene_ids": [],
        "entity_ids": [],
        "foreshadowing_event_ids": [],
        "revelation_event_ids": [],
    }
    client.execute_read.return_value = [row]
    with patch.object(stories, "get_neo4j_client", return_value=client):
        loaded = stories.neo4j_get_plot_thread(uuid4())
    assert loaded is not None and loaded.created_at == stamp.to_native()


def test_updating_a_template_writes_the_change() -> None:
    collection = MagicMock()
    collection.update_one.return_value.matched_count = 1
    client = MagicMock()
    client.get_collection.return_value = collection
    saved = MagicMock()
    with (
        patch.object(templates, "get_mongodb_client", return_value=client),
        patch.object(templates, "mongodb_get_entity_template", return_value=saved),
    ):
        assert templates.mongodb_update_entity_template(uuid4(), EntityTemplateUpdate(name="Guard")) is saved
    assert collection.update_one.call_args.args[1]["$set"]["name"] == "Guard"


def test_a_pack_with_lineage_stores_parent_ids_as_strings() -> None:
    """BSON cannot encode a UUID, and the lineage count queries by string."""
    client, collection = _pack_store()
    parent = uuid4()
    with patch.object(kp, "get_mongodb_client", return_value=client):
        kp.mongodb_create_knowledge_pack(
            KnowledgePackCreate(name="Clone", description="", pack_type=KnowledgePackType.CUSTOM, parent_pack_ids=[parent])
        )
    assert collection.insert_one.call_args.args[0]["parent_pack_ids"] == [str(parent)]


def test_the_quality_report_runs_on_a_real_completeness_result() -> None:
    """The publish gate mocked this result, so the report's own crash went unseen."""
    client, collection = _pack_store()
    with patch.object(kp, "get_mongodb_client", return_value=client):
        pack = kp.mongodb_create_knowledge_pack(
            KnowledgePackCreate(
                name="Base", description="", pack_type=KnowledgePackType.CUSTOM, status=KnowledgePackStatus.READY
            )
        )
        collection.find_one.return_value = collection.insert_one.call_args.args[0]
        report = kp.mongodb_pack_quality_report(uuid4())
    assert pack.name == report["pack_name"]
    assert report["categories"] and all(isinstance(v, dict) for v in report["categories"].values())


@pytest.mark.parametrize(("rel_type", "edge"), [("KNOWS", "KNOWS"), ("ALLY_OF", "RELATED_TO")])
def test_the_edge_label_is_one_the_relationship_readers_parse(rel_type: str, edge: str) -> None:
    client = MagicMock()
    client.execute_read.return_value = [{"aid": "a", "bid": "b"}]
    with patch.object(entities, "get_neo4j_client", return_value=client):
        entities.neo4j_create_character_relationship(uuid4(), uuid4(), rel_type)
    query, params = client.execute_write.call_args.args
    assert f"[r:{edge} " in query and params["rel_type"] == rel_type


def test_prompt_collections_scope_keeps_the_shared_ones() -> None:
    from monitor_data.schemas.prompt_collections import PromptCollectionFilter
    from monitor_data.tools.mongodb_tools import prompt_collections

    client, world = MagicMock(), uuid4()
    rows = client.__getitem__.return_value
    rows.count_documents.return_value = 0
    with patch.object(prompt_collections, "get_mongodb_client", return_value=client):
        prompt_collections.mongodb_list_prompt_collections(PromptCollectionFilter(universe_ids=[world]))
        assert rows.find.call_args.args[0] == {"$and": [{"universe_id": {"$in": [str(world), None]}}]}
        prompt_collections.mongodb_list_prompt_collections(PromptCollectionFilter(universe_ids=[]))
        assert rows.find.call_args.args[0] == {"$and": [{"universe_id": {"$in": [None]}}]}


def test_updating_a_random_table_returns_it() -> None:
    from monitor_data.schemas.random_tables import RandomTableUpdate
    from monitor_data.tools.mongodb_tools import random_tables

    client, table = MagicMock(), object()
    with (
        patch.object(random_tables, "get_mongodb_client", return_value=client),
        patch.object(random_tables, "mongodb_get_random_table", return_value=table),
    ):
        assert random_tables.mongodb_update_random_table(uuid4(), RandomTableUpdate(name="new")) is table
    assert client.get_collection.return_value.update_one.called


@pytest.mark.parametrize(("code", "expected"), [("NoSuchBucket", []), ("AccessDenied", None)])
def test_a_bucket_nothing_was_uploaded_to_is_empty(code: str, expected: list[str] | None) -> None:
    """Forking a world listed its files before any upload had made the bucket."""
    import asyncio
    from contextlib import asynccontextmanager

    from botocore.exceptions import ClientError
    from monitor_data.db.minio import MinIOClient

    async def pages(**_: object):
        raise ClientError({"Error": {"Code": code}}, "ListObjectsV2")
        yield

    s3 = MagicMock()
    s3.get_paginator.return_value.paginate = pages

    @asynccontextmanager
    async def connect():
        yield s3

    client = MinIOClient.__new__(MinIOClient)
    client._bucket = "b"
    client._uses_local_storage = lambda: False  # type: ignore[method-assign]
    client._s3 = connect  # type: ignore[method-assign]
    if expected is None:
        with pytest.raises(ClientError):
            asyncio.run(client.list_keys("x/"))
    else:
        assert asyncio.run(client.list_keys("x/")) == expected


def test_a_fork_copies_the_entities_create_wrote() -> None:
    """It looked for an edge nothing writes, so every fork came out empty."""
    from monitor_data.tools.neo4j_tools import core

    old = str(uuid4())
    client = MagicMock()
    client.execute_read.side_effect = lambda q, _: (
        [{"e": {"id": old, "name": "Ana", "is_archetype": False}}] if "HAS_ENTITY" in q and "RETURN e" in q else []
    )
    with (
        patch.object(core, "get_neo4j_client", return_value=client),
        patch.object(core, "neo4j_get_universe", return_value=MagicMock()),
    ):
        result = core.neo4j_fork_universe(uuid4(), "fork")
    assert result["entities_cloned"] == 1
    clone = client.execute_write.call_args.args[1]["props"]
    assert clone["name"] == "Ana" and clone["id"] != old and clone["universe_id"] == result["new_universe_id"]


def test_deleting_a_world_reaches_the_entities_create_wrote() -> None:
    from monitor_data.tools.neo4j_tools import core

    client = MagicMock()
    with patch.object(core, "get_neo4j_client", return_value=client), patch.object(core, "verify_node_exists"):
        core.neo4j_delete_universe(uuid4(), force=True)
    assert "HAS_ENTITY" in client.execute_write.call_args.args[0]
