"""Deleting a world leaves nothing of it behind, and nothing else touched (M-8, DL-1)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import mongomock
import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

from monitor_data.tools import world_delete

pytestmark = pytest.mark.unit

VECTORS = ("memories", "memories__gemini-embedding", "scenes__gemini-embedding", "snippets__gemini-embedding")


class FakeMinio:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def list_keys(self, prefix: str) -> list[str]:
        return [k for k in self.keys if k.startswith(prefix)]

    async def delete(self, key: str) -> None:
        self.keys.discard(key)


class World:
    """Ids of one world, and a record in every place its data can be."""

    def __init__(self) -> None:
        self.uid, self.story, self.scene, self.npc, self.chat = (str(uuid4()) for _ in range(5))
        self.conversation, self.proposal, self.prompts, self.card = (str(uuid4()) for _ in range(4))
        self.prefix = world_delete.world_collection_prefix(self.uid)
        self.short = self.uid.replace("-", "")[:12]

    def documents(self) -> dict[str, dict[str, Any]]:
        return {
            "scenes": {"scene_id": self.scene, "universe_id": self.uid, "story_id": self.story},
            "chat_sessions": {"id": self.chat, "world_id": self.uid},
            "chat_messages": {"session_id": self.chat},
            "conversations": {"conversation_id": self.conversation, "npc_ids": [self.npc]},
            "character_memories": {"entity_id": self.npc},
            "character_sheets": {"entity_id": self.npc},
            "story_outlines": {"story_id": self.story},
            "story_ledger": {"story_id": self.story},
            "resolutions": {"scene_id": self.scene},
            "roleplay_errors": {"conversation_id": self.conversation},
            "proposed_changes": {"proposal_id": self.proposal, "content": {"universe_id": self.uid}},
            "merge_proposals": {"content": {"conversation_id": self.conversation}},
            "canon_verdicts": {"proposal_id": self.proposal},
            "change_log": {"subject_id": self.npc},
            "prompt_collections": {"collection_id": self.prompts, "universe_id": self.uid},
            "prompt_collection_versions": {"collection_id": self.prompts},
            "rule_overrides": {"scope_id": self.story},
            "marketplace_listings": {"source_ref": self.uid},
            "transcripts": {"universe_id": self.uid, "audio_key": f"audio/{self.uid}/a.mp3"},
            "a_collection_nobody_has_written_yet": {"universe_id": self.uid},
        }

    def files(self) -> set[str]:
        folders = (f"audio/{self.uid}/a.mp3", f"assets/universe_{self.uid}/map.png", f"{self.short}/fork.png")
        return {*folders, f"assets/scene/{self.scene}.png", f"assets/portrait/{self.card}.png"}


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch):
    mongo = mongomock.MongoClient()
    minio = FakeMinio()
    qdrant = AsyncQdrantClient(location=":memory:")
    for name in VECTORS:
        await qdrant.create_collection(name, vectors_config=VectorParams(size=2, distance=Distance.COSINE))
    worlds: dict[str, World] = {}

    class Client:
        def get_database(self) -> Any:
            return mongo["monitor"]

        def get_client(self) -> Any:
            return qdrant

    monkeypatch.setattr(world_delete, "get_mongodb_client", Client)
    monkeypatch.setattr(world_delete, "get_qdrant_client", Client)
    monkeypatch.setattr(world_delete, "get_minio_client", lambda: minio)
    monkeypatch.setattr(
        world_delete, "neo4j_world_node_ids", lambda uid: [worlds[str(uid)].story, worlds[str(uid)].npc]
    )

    async def add() -> World:
        w = World()
        worlds[w.uid] = w
        db = mongo["monitor"]
        for name, doc in w.documents().items():
            db[name].insert_one(dict(doc))
        db["generated_assets"].insert_many(
            [
                {"universe_id": w.uid, "scene_id": w.scene, "minio_key": f"assets/scene/{w.scene}.png"},
                {"universe_id": w.uid, "character_id": w.card, "minio_key": f"assets/portrait/{w.card}.png"},
            ]
        )
        db["characters"].insert_one(
            {"id": w.card, "entity_id": w.npc, "default_universe_id": w.uid, "versions": [{"entity_id": w.npc}]}
        )
        db["documents"].insert_one({"doc_id": str(uuid4()), "universe_id": w.uid})
        db[f"{w.prefix}scenes"].insert_one({"scene_id": str(uuid4()), "universe_id": w.uid})
        for collection in ("checkpoints", "checkpoint_writes"):
            mongo["checkpointing_db"][collection].insert_many(
                [{"thread_id": w.scene}, {"thread_id": f"story-{w.story}"}]
            )
        for name in VECTORS:
            key = {"universe_id": w.uid} if name.startswith("snippets") else {"entity_id": w.npc}
            await qdrant.upsert(name, [PointStruct(id=str(uuid4()), vector=[1.0, 0.0], payload=key)])
        await qdrant.create_collection(
            f"world_{w.short}", vectors_config=VectorParams(size=2, distance=Distance.COSINE)
        )
        minio.keys |= w.files()
        return w

    return mongo, minio, qdrant, add


def _mentions(mongo: Any, world: World) -> set[str]:
    """Every collection, in any database, that still says one of the world's ids."""
    ids = (world.uid, world.story, world.scene, world.npc, world.chat, world.conversation, world.proposal)
    return {
        name
        for database in ("monitor", "checkpointing_db")
        for name in mongo[database].list_collection_names()
        for doc in mongo[database][name].find()
        if any(i in str(doc) for i in (*ids, world.prompts))
    }


async def test_nothing_of_the_world_is_left_and_the_other_world_is_whole(stores) -> None:
    mongo, minio, qdrant, add = stores
    gone, stays = await add(), await add()
    before = _mentions(mongo, stays)

    await world_delete.delete_world_records(gone.uid)

    # The book stays in the library and remembers where it was uploaded.
    assert _mentions(mongo, gone) == {"documents"}
    assert minio.keys & gone.files() == {f"assets/portrait/{gone.card}.png"}
    assert not [n for n in mongo["monitor"].list_collection_names() if n.startswith(gone.prefix)]
    names = {c.name for c in (await qdrant.get_collections()).collections}
    assert f"world_{gone.short}" not in names

    assert _mentions(mongo, stays) == before
    assert stays.files() <= minio.keys
    assert f"world_{stays.short}" in names
    counts = {name: (await qdrant.count(name)).count for name in VECTORS}
    assert counts == {name: 2 if name.startswith("snippets") else 1 for name in VECTORS}


async def test_what_is_in_another_world_stays_even_if_it_links_here(stores) -> None:
    """Another user's record can name this world's ids; it is not ours to delete."""
    mongo, _, qdrant, add = stores
    gone, other = await add(), await add()
    db = mongo["monitor"]
    db["scenes"].insert_one({"scene_id": "theirs", "universe_id": other.uid, "story_id": gone.story})
    db["chat_messages"].insert_one({"session_id": "x", "scene_id": "theirs"})
    db["proposed_changes"].insert_one(
        {"proposal_id": "theirs", "scene_id": gone.scene, "content": {"universe_id": other.uid}}
    )
    payload = {"universe_id": other.uid, "entity_id": gone.npc}
    await qdrant.upsert("memories", [PointStruct(id=str(uuid4()), vector=[1.0, 0.0], payload=payload)])

    await world_delete.delete_world_records(gone.uid)

    assert db["scenes"].count_documents({"scene_id": "theirs"}) == 1
    assert db["chat_messages"].count_documents({"scene_id": "theirs"}) == 1
    assert db["proposed_changes"].count_documents({"proposal_id": "theirs"}) == 1
    assert (await qdrant.count("memories")).count == 2


async def test_a_character_card_keeps_its_portrait_but_not_its_links(stores) -> None:
    mongo, _, _, add = stores
    world = await add()
    await world_delete.delete_world_records(world.uid)
    card = mongo["monitor"]["characters"].find_one({"id": world.card})
    assert (card["entity_id"], card["default_universe_id"], card["versions"]) == (None, None, [])
    portrait = mongo["monitor"]["generated_assets"].find_one({"character_id": world.card})
    assert portrait["universe_id"] is None


async def test_an_interrupted_delete_continues(stores, monkeypatch: pytest.MonkeyPatch) -> None:
    mongo, _, _, add = stores
    world = await add()
    real = mongomock.collection.Collection.delete_many

    def fails_on_a_root(self: Any, *args: Any, **kwargs: Any) -> Any:
        if self.name == "conversations":
            raise ConnectionError("mongo went away")
        return real(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(mongomock.collection.Collection, "delete_many", fails_on_a_root)
        with pytest.raises(ConnectionError):
            await world_delete.delete_world_records(world.uid)
    await world_delete.delete_world_records(world.uid)
    assert _mentions(mongo, world) == {"documents"}


async def test_contents_count_what_is_in_the_world(stores) -> None:
    _, _, _, add = stores
    world, _ = await add(), await add()
    assert world_delete.world_contents(world.uid) == {"scenes": 1, "chats": 1, "memories": 1}


async def test_a_running_ingest_is_noticed(stores) -> None:
    mongo, _, _, add = stores
    world = await add()
    mongo["monitor"]["ingestion_jobs"].insert_one({"universe_id": world.uid, "status": "completed"})
    assert not world_delete.world_is_being_ingested_into(world.uid)
    mongo["monitor"]["ingestion_jobs"].insert_one({"universe_id": world.uid, "status": "analyzing"})
    assert world_delete.world_is_being_ingested_into(world.uid)
