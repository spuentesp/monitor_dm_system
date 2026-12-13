"""Delete a world together with everything that exists because of it (M-8, DL-1).

LAYER: 1 (data-layer)
CALLED BY: the universes router, which checks ownership and asks for confirmation

A world's data is spread over Neo4j, MongoDB (shared collections, its own
``w<id>_`` ones, and the LangGraph checkpoints in a separate database), Qdrant
and object storage. What is the user's library stays: books, packs, game systems
and character cards, the cards without their links into the world.

Callers run :func:`delete_world_records` first and remove the graph and the
ownership row last. Every step can run again, so a failure half way leaves a
world its owner can still see and delete, not data nobody can reach.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Iterator
from typing import Any
from uuid import UUID

import structlog
from qdrant_client.models import FieldCondition, Filter, IsEmptyCondition, MatchAny, MatchValue, PayloadField

from monitor_data.db.embedding_index import PhysicalName
from monitor_data.db.minio import get_minio_client
from monitor_data.db.mongodb import get_mongodb_client
from monitor_data.db.qdrant import get_qdrant_client
from monitor_data.tenancy import assert_universe_write
from monitor_data.tools.neo4j_tools.core import world_node_ids

log = structlog.get_logger()

# The user's library: it outlives the worlds it was used in.
LIBRARY_COLLECTIONS = frozenset(
    {
        "book_leases",
        "book_records",
        "characters",
        "documents",
        "game_systems",
        "gm_profiles",
        "image_generation_settings",
        "ingestion_jobs",
        "knowledge_packs",
        "lorebook_configs",
        "lorebook_entries",
        "snippets",
        "tag_definitions",
        "tone_profiles",
    }
)

# A document goes when one of these names the world or something in it. Every
# other collection is searched, so a new one is covered without being listed.
LINK_FIELDS = (
    "universe_id",
    "world_id",
    "story_id",
    "scene_id",
    "session_id",
    "conversation_id",
    "entity_id",
    "entity_ids",
    "npc_ids",
    "character_id",
    "party_id",
    "proposal_id",
    "collection_id",
    "encounter_id",
    "fact_id",
    "old_fact_id",
    "scope_id",
    "subject_id",
    "source_ref",
    "content.universe_id",
    "content.story_id",
    "content.scene_id",
    "content.session_id",
    "content.conversation_id",
    "content.entity_id",
    "content.entity_ids",
    "payload.universe_id",
    "metadata.story_id",
)

# What says which world a document is in. One that names another world stays, even
# if it links to something in this one: it is that world's, maybe another user's.
_HOME_FIELDS = ("universe_id", "world_id", "content.universe_id", "payload.universe_id")

# Documents that others point at, and the field they are pointed at by. They go
# after the rest, so an interrupted run still finds what hangs from them.
_ROOTS = {
    "scenes": "scene_id",
    "chat_sessions": "id",
    "conversations": "conversation_id",
    "proposed_changes": "proposal_id",
    "prompt_collections": "collection_id",
    "play_sessions": "session_id",
    "combat_encounters": "encounter_id",
}

# A book's worker is writing, or can go on writing later.
UNFINISHED_INGEST = ("pending", "running", "indexing", "analyzing", "retrying", "backing_off", "paused")

# A character card's portraits are the card's, even if made inside the world.
_CARD_IMAGES = ("generated_assets", "visual_identities")
_FILE_FIELDS = {"generated_assets": "minio_key", "transcripts": "audio_key", "binary_assets": "object_key"}
_CHECKPOINT_DATABASE = "checkpointing_db"
# Vectors of books. The rest are about what is in a world.
_LIBRARY_VECTORS = ("snippets",)
_OWN_PREFIX = re.compile(r"w[0-9a-f]{12}_")
_BATCH = 5000


def world_collection_prefix(universe_id: UUID | str) -> str:
    """The prefix of the collections that belong to one world only."""
    return f"w{UUID(str(universe_id)).hex[:12]}_"


def _batches(ids: Iterable[str]) -> Iterator[list[str]]:
    ordered = sorted(ids)
    for start in range(0, len(ordered), _BATCH):
        yield ordered[start : start + _BATCH]


def _linked(uid: str, ids: list[str]) -> dict[str, Any]:
    """Documents that link to one of ``ids`` and are not in a world other than ``uid``."""
    here = [{field: {"$in": [uid, None, ""]}} for field in _HOME_FIELDS]
    return {"$and": [*here, {"$or": [{field: {"$in": ids}} for field in LINK_FIELDS]}]}


def _shared_collections(database: Any) -> list[str]:
    """Collections every world shares. Named in full: ``get_collection`` adds the
    active world's prefix, which can be another world's."""
    return sorted(
        n for n in database.list_collection_names() if not _OWN_PREFIX.match(n) and not n.startswith("system.")
    )


def world_ids(universe_id: UUID | str) -> set[str]:
    """The world's id and those of its graph nodes, scenes, chats and the like."""
    uid = str(UUID(str(universe_id)))
    database = get_mongodb_client().get_database()
    ids = {uid, *world_node_ids(UUID(uid))}
    for prefix in ("", world_collection_prefix(uid)):
        for name, key in _ROOTS.items():
            collection = database[f"{prefix}{name}"]
            for batch in _batches(ids):
                ids |= {str(v) for v in collection.distinct(key, _linked(uid, batch)) if v}
    return ids


def world_contents(universe_id: UUID | str) -> dict[str, int]:
    """What deleting the world would take, for the confirmation."""
    uid = str(UUID(str(universe_id)))
    ids = world_ids(uid)
    database = get_mongodb_client().get_database()

    def count(name: str) -> int:
        return sum(int(database[name].count_documents(_linked(uid, batch))) for batch in _batches(ids))

    return {"scenes": count("scenes"), "chats": count("chat_sessions"), "memories": count("character_memories")}


def world_is_being_ingested_into(universe_id: UUID | str) -> bool:
    """Whether a book is being read into the world: its worker would write on after the delete."""
    jobs = get_mongodb_client().get_database()["ingestion_jobs"]
    running = {"$in": list(UNFINISHED_INGEST)}
    return jobs.find_one({"universe_id": str(UUID(str(universe_id))), "status": running}) is not None


def world_chat_ids(universe_id: UUID | str) -> list[str]:
    """Chat sessions played in the world, whose live loops have to stop first."""
    uid = str(UUID(str(universe_id)))
    sessions = get_mongodb_client().get_database()["chat_sessions"]
    return [str(v) for v in sessions.distinct("id", {"$or": [{"universe_id": uid}, {"world_id": uid}]})]


async def delete_world_records(universe_id: UUID | str) -> dict[str, int]:
    """Delete the world's files, vectors, checkpoints and documents.

    The graph and the ownership row are the caller's last step. Raises if any
    store fails; running it again continues.
    """
    uid = str(UUID(str(universe_id)))
    await asyncio.to_thread(assert_universe_write, uid, resource="universe_delete")
    ids = await asyncio.to_thread(world_ids, uid)
    cards = await asyncio.to_thread(_cards_with_images, uid, ids)
    files = await _delete_files(uid, ids, cards)
    vectors = await _delete_vectors(uid, ids)
    documents = await asyncio.to_thread(_delete_documents, uid, ids, cards)
    result = {"files": files, "vectors": vectors, "documents": documents}
    log.info("world_records_deleted", universe_id=uid, **result)
    return result


def _cards_with_images(uid: str, ids: set[str]) -> list[str]:
    """Character cards whose portraits were made in the world."""
    database = get_mongodb_client().get_database()
    named: set[str] = set()
    for name in _CARD_IMAGES:
        for batch in _batches(ids):
            named |= {str(v) for v in database[name].distinct("character_id", _linked(uid, batch)) if v}
    return [str(v) for v in database["characters"].distinct("id", {"id": {"$in": sorted(named - ids)}})]


async def _delete_files(uid: str, ids: set[str], cards: list[str]) -> int:
    minio = get_minio_client()
    database = get_mongodb_client().get_database()
    keys: set[str] = set()

    def recorded() -> set[str]:
        found: set[str] = set()
        for prefix in ("", world_collection_prefix(uid)):
            for name, field in _FILE_FIELDS.items():
                for batch in _batches(ids):
                    query = {"$and": [_linked(uid, batch), {"character_id": {"$nin": cards}}]}
                    found |= {str(v) for v in database[f"{prefix}{name}"].distinct(field, query) if v}
        # A card's avatar is the key of the image it was chosen from.
        kept = database["characters"].distinct("avatar_url", {"avatar_url": {"$in": sorted(found)}})
        return found - {str(k) for k in kept}

    keys |= await asyncio.to_thread(recorded)
    for folder in (f"audio/{uid}/", f"assets/universe_{uid}/", f"{UUID(uid).hex[:12]}/"):
        keys.update(await minio.list_keys(folder))
    for key in sorted(keys):
        await minio.delete(key)
    return len(keys)


async def _delete_vectors(uid: str, ids: set[str]) -> int:
    """From every embedding model's collections, not only the active one's."""
    client = get_qdrant_client().get_client()
    own = f"world_{UUID(uid).hex[:12]}"
    deleted = 0
    here = Filter(
        should=[
            FieldCondition(key="universe_id", match=MatchValue(value=uid)),
            IsEmptyCondition(is_empty=PayloadField(key="universe_id")),
        ]
    )
    for description in (await client.get_collections()).collections:
        # Already the stored name; without this it would be translated again.
        name = PhysicalName(description.name)
        if name == own:
            await client.delete_collection(name)
            continue
        if name.split("__", 1)[0] in _LIBRARY_VECTORS:
            continue
        for batch in _batches(ids):
            links = [
                FieldCondition(key=field, match=MatchAny(any=batch))
                for field in ("universe_id", "story_id", "scene_id", "entity_id")
            ]
            match = Filter(must=[here, Filter(should=list(links))])
            count = (await client.count(name, count_filter=match, exact=True)).count
            if count:
                await client.delete(name, points_selector=match, wait=True)
                deleted += count
    return deleted


def _delete_documents(uid: str, ids: set[str], cards: list[str]) -> int:
    database = get_mongodb_client().get_database()
    deleted = 0

    threads = [*ids, *(f"story-{i}" for i in ids)]
    checkpoints = database.client[_CHECKPOINT_DATABASE]
    for name in checkpoints.list_collection_names():
        for batch in _batches(threads):
            deleted += checkpoints[name].delete_many({"thread_id": {"$in": batch}}).deleted_count

    names = [n for n in _shared_collections(database) if n not in LIBRARY_COLLECTIONS]
    for name in sorted(names, key=lambda n: n in _ROOTS):
        for batch in _batches(ids):
            query = _linked(uid, batch)
            if name in _CARD_IMAGES and cards:
                card_images = {"$and": [query, {"character_id": {"$in": cards}}]}
                database[name].update_many(
                    card_images, {"$set": {"universe_id": None, "story_id": None, "scene_id": None}}
                )
            deleted += database[name].delete_many(query).deleted_count

    _unlink_cards(database["characters"], ids)
    prefix = world_collection_prefix(uid)
    for name in database.list_collection_names():
        if name.startswith(prefix):
            deleted += database[name].estimated_document_count()
            database.drop_collection(name)
    return deleted


def _unlink_cards(characters: Any, ids: set[str]) -> None:
    for batch in _batches(ids):
        inside = {"$in": batch}
        for field in ("entity_id", "default_universe_id", "source_universe_id"):
            characters.update_many({field: inside}, {"$set": {field: None}})
        for field in ("entity_id", "universe_id"):
            characters.update_many({f"versions.{field}": inside}, {"$pull": {"versions": {field: inside}}})
