"""Ownership authorization helpers (multi-tenancy Phase 3).

Postgres is the authoritative ownership registry for Neo4j roots
(plan D3): ``multiverses.owner_id`` owns a Multiverse, ``worlds.owner_id``
owns a Universe, and all world-descendant data inherits through the
validated ``universe_id`` chain.

Rules (plan D4):
- A missing, unregistered, or foreign private ID returns the same generic
  404 as a nonexistent ID — private existence is never revealed.
- Ownership filters are applied in the storage query (ID predicate in
  Cypher / WHERE clause in SQL) BEFORE pagination; an empty owned-ID set
  yields an empty list, never an unscoped fallback.
- In ``MONITOR_AUTH_DISABLED`` local mode the fixed local account is admin
  and legacy data is backfilled to it, so checks pass (``via == "local"``).
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID


from collections.abc import Awaitable, Callable, Iterable

from monitor_agents.utils.world_language import bind_world
from fastapi import Depends, HTTPException, Request, status

from monitor_data.db.postgres import PostgresClient
from monitor_data.schemas.base import IngestionStatus

from monitor_ui.auth import Principal, get_current_user, get_postgres

_NOT_FOUND = "Not found"


def _is_local_mode(principal: Principal) -> bool:
    """Auth-disabled local development: the local admin retains full access.

    Fail closed: a principal without a ``via`` attribute raises
    AttributeError rather than being treated as local mode.
    """
    return principal.via == "local"


async def require_multiverse_owner(
    db: PostgresClient,
    principal: Principal,
    multiverse_id: str | UUID,
) -> dict[str, Any]:
    """Return the registry row iff the principal owns the multiverse, else 404."""
    if _is_local_mode(principal):
        return {"id": str(multiverse_id), "owner_id": principal.user_id}
    row = await db.multiverse_get_for_owner(_uuid_or_404(multiverse_id), principal.user_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return row


async def require_universe_owner(
    db: PostgresClient,
    principal: Principal,
    universe_id: str | UUID | None,
) -> dict[str, Any]:
    """Return the registry row iff the principal owns the universe, else 404."""
    if universe_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    row: dict[str, Any] | None
    if _is_local_mode(principal):
        row = {"id": str(universe_id), "owner_id": principal.user_id}
    else:
        row = await db.world_get_for_owner(str(universe_id), principal.user_id)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    # The request is about this world: what its agents write is in its
    # language (P-8). Only after the owner check passes.
    bind_world(universe_id)
    return row


async def owned_multiverse_ids(db: PostgresClient, principal: Principal) -> list[str] | None:
    """IDs of multiverses the principal owns, for owner-scoped Neo4j lists.

    Returns ``None`` in auth-disabled local mode (unscoped). Otherwise a
    possibly-empty list: empty means the caller owns nothing and must get
    an empty result, NEVER an unscoped fallback.
    """
    if _is_local_mode(principal):
        return None
    rows = await db.multiverses_list(principal.user_id)
    return [str(r["id"]) for r in rows]


async def owned_world_ids(db: PostgresClient, principal: Principal) -> list[str] | None:
    """IDs of universes the principal owns, for owner-scoped Neo4j lists.

    Returns ``None`` in auth-disabled local mode (unscoped). Otherwise a
    possibly-empty list: empty means the caller owns nothing and must get
    an empty result, NEVER an unscoped fallback.
    """
    if _is_local_mode(principal):
        return None
    rows = await db.worlds_list(principal.user_id)
    return [str(r["id"]) for r in rows]


async def owned_entity_ids(db: PostgresClient, principal: Principal) -> list[str] | None:
    """Every graph entity in the caller's universes (None = local mode, unscoped)."""
    owned = await owned_world_ids(db, principal)
    if owned is None:
        return None
    from monitor_data.db.neo4j import get_neo4j_client

    rows = get_neo4j_client().execute_read(
        "MATCH (e:Entity) WHERE e.universe_id IN $owned RETURN e.id AS id", {"owned": owned}
    )
    return [str(r["id"]) for r in rows]


def owned_character_ids(principal: Principal) -> list[str] | None:
    """Ids of the caller's standalone cards (None = local mode, unscoped)."""
    if _is_local_mode(principal):
        return None
    cards = _characters_collection().find(character_owner_predicate(principal), {"id": 1})
    return [str(c["id"]) for c in cards if c.get("id")]


def _characters_collection() -> Any:
    """Mongo ``characters`` collection (standalone cards; rootless)."""
    from monitor_data.db.mongodb import get_mongodb_client

    return get_mongodb_client().get_collection("characters")


def character_owner_predicate(principal: Principal) -> dict[str, Any]:
    """Mongo predicate fragment scoping queries to the principal's cards.

    Empty in auth-disabled local mode (legacy cards belong to the local
    account). Never omit the predicate silently in enforced mode.
    """
    if _is_local_mode(principal):
        return {}
    return {"owner_id": str(principal.user_id)}


async def require_character_owner(principal: Principal, character_id: str) -> dict[str, Any]:
    """Return the character doc iff the principal owns it, else 404.

    The owner predicate is part of the Mongo query; foreign and missing IDs
    return the identical generic 404. Auth-disabled local mode: the local
    account owns all legacy cards.
    """
    if _is_local_mode(principal):
        return {"id": character_id, "owner_id": principal.user_id}
    query: dict[str, Any] = {"id": character_id, **character_owner_predicate(principal)}
    doc = _characters_collection().find_one(query)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return dict(doc)


async def _universe_of_story(story_id: str | UUID) -> str | None:
    """Resolve a Story node's universe_id from Neo4j (None if missing)."""
    from monitor_data.db.neo4j import get_neo4j_client

    rows = get_neo4j_client().execute_read(
        "MATCH (s:Story {id: $id}) RETURN s.universe_id AS uid",
        {"id": str(story_id)},
    )
    return rows[0]["uid"] if rows else None


async def _universe_of_scene(scene_id: str | UUID) -> str | None:
    """Resolve a scene's universe_id (None if missing).

    Play writes scenes to Mongo only; a Neo4j Scene node is the exception. With
    the graph lookup alone, owners got a 404 on their own scenes.
    """
    from monitor_data.db.mongodb import get_mongodb_client
    from monitor_data.db.neo4j import get_neo4j_client

    rows = get_neo4j_client().execute_read(
        "MATCH (sc:Scene {id: $id}) RETURN sc.universe_id AS uid",
        {"id": str(scene_id)},
    )
    if rows and rows[0]["uid"]:
        return str(rows[0]["uid"])
    doc = get_mongodb_client().get_collection("scenes").find_one({"scene_id": str(scene_id)}, {"universe_id": 1})
    return str(doc["universe_id"]) if isinstance(doc, dict) and doc.get("universe_id") else None


async def require_story_owner(db: PostgresClient, principal: Principal, story_id: str | UUID) -> None:
    """Stories inherit ownership through their universe chain (plan D3)."""
    if _is_local_mode(principal):
        return
    uid = await _universe_of_story(story_id)
    if uid is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_universe_owner(db, principal, uid)


async def require_scene_owner(db: PostgresClient, principal: Principal, scene_id: str | UUID) -> None:
    """Scenes inherit ownership through their universe (plan D3)."""
    if _is_local_mode(principal):
        return
    uid = await _universe_of_scene(scene_id)
    if uid is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_universe_owner(db, principal, uid)


async def require_play_session_owner(db: PostgresClient, principal: Principal, session_id: str | UUID) -> None:
    """PlaySessions (Mongo) inherit ownership via their universe_id."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools.play_sessions import mongodb_get_play_session

    session = mongodb_get_play_session(UUID(_uuid_or_404(session_id)))
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_universe_owner(db, principal, session.universe_id)


async def require_asset_owner(db: PostgresClient, principal: Principal, asset: Any) -> None:
    """Generated assets authorize through their owning universe or character.

    An asset with neither linkage fails closed (404) — object-key knowledge
    is never sufficient (plan: authorize downloads via owning resource).
    """
    if _is_local_mode(principal):
        return
    uid = getattr(asset, "universe_id", None)
    if uid:
        await require_universe_owner(db, principal, uid)
        return
    cid = getattr(asset, "character_id", None)
    if cid:
        await require_character_owner(principal, str(cid))
        return
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


def _chat_sessions_collection() -> Any:
    """Mongo ``chat_sessions`` collection (source of truth for session docs)."""
    from monitor_data.db.mongodb import get_mongodb_client

    return get_mongodb_client().get_collection("chat_sessions")


async def require_chat_session_owner(principal: Principal, session_id: str) -> dict[str, Any]:
    """Return the chat-session doc iff the principal owns it, else 404.

    The owner predicate is applied in the Mongo query itself — the Redis
    index is never trusted as proof of ownership. In auth-disabled local
    mode legacy sessions without ``owner_id`` belong to the local account.
    """
    col = _chat_sessions_collection()
    if _is_local_mode(principal):
        doc = col.find_one({"id": session_id})
    else:
        doc = col.find_one({"id": session_id, "owner_id": str(principal.user_id)})
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return dict(doc)


async def require_session_log_entry_owner(db: PostgresClient, principal: Principal, log_entry_id: str) -> None:
    """A Session Recorder entry belongs to the chat session it was logged in.

    G03 (CF-1 amendment): only the session owner may edit/strike/restore a
    logged entry. The message doc carries the ``session_id``; ownership then
    chains through ``require_chat_session_owner``. Foreign and missing entry
    ids get the same generic 404.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.db.mongodb import get_mongodb_client

    col = get_mongodb_client().get_collection("chat_messages")
    doc = col.find_one({"id": log_entry_id}, {"session_id": 1})
    if not isinstance(doc, dict) or not doc.get("session_id"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_chat_session_owner(principal, str(doc["session_id"]))


def _conversations_collection() -> Any:
    """Mongo ``conversations`` collection (light-RP transcripts)."""
    from monitor_data.db.mongodb import get_mongodb_client

    return get_mongodb_client().get_collection("conversations")


async def require_conversation_owner(db: PostgresClient, principal: Principal, conversation_id: str) -> None:
    """A conversation belongs to the character its transcript speaks with.

    Resolved through ``client_session.character_id`` (OpenAI-compat flows),
    then through a caller-owned standalone card whose incarnation is one of
    the conversation's NPCs (covers pre-registry Conversatory hosts), then
    through the NPC entities' universe chain. Foreign or missing ids get the
    generic 404 — this is the check that keeps the in-process conversation
    loop cache (``character_conversation._LOOPS``) unreachable with another
    user's conversation id.
    """
    if _is_local_mode(principal):
        return
    try:
        UUID(str(conversation_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from None
    doc = _conversations_collection().find_one(
        {"conversation_id": str(conversation_id)},
        {"client_session": 1, "npc_ids": 1},
    )
    if not isinstance(doc, dict):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    cs = doc.get("client_session")
    if isinstance(cs, dict) and cs.get("character_id"):
        await require_character_owner(principal, str(cs["character_id"]))
        return
    npc_ids = {str(n) for n in (doc.get("npc_ids") or [])}
    if npc_ids:
        for card in _characters_collection().find(character_owner_predicate(principal)):
            incarnations = {str(v.get("entity_id")) for v in (card.get("versions") or [])}
            incarnations.add(str(card.get("entity_id") or ""))
            if incarnations & npc_ids:
                return
        await require_entities_owner(db, principal, npc_ids)
        return
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


# ---------------------------------------------------------------------------
# Common resource-ownership resolvers (single implementation, shared by all
# routers — see ``resource_route_guard`` below). Each resolver maps one
# path/query parameter name to the ownership check for that resource kind.
# Every resolver fails closed with the generic 404 for foreign/missing IDs.
# ---------------------------------------------------------------------------


async def require_character_scope(db: PostgresClient, principal: Principal, character_id: str) -> None:
    """Character scope, including ``universe:<id>`` pseudo-characters."""
    if character_id.startswith("universe:"):
        await require_universe_owner(db, principal, character_id[len("universe:") :])
    else:
        await require_character_owner(principal, character_id)


async def require_ingestion_job_owner(db: PostgresClient, principal: Principal, job_id: str) -> None:
    """Ingestion jobs are tenancy-checked by strict creator match.

    The rule (aligned with ``ingest._check_job_owner``): the job must exist
    and its ``owner_id`` must be the caller. Universe ownership is NOT
    proof of creation (plan D3: universes are single-owner, but a job may
    outlive or predate the owner stamp). Ownerless legacy jobs fail closed
    — they were already excluded from owner-scoped list filters; use
    ``mongodb_set_ingestion_job_owner`` to backfill. A foreign or missing
    job gets the generic 404.

    A job flagged as a duplicate points at the document it matched, and before
    2026-12-13 that could be another user's: such a job opens nothing.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_get_ingestion_job, mongodb_source_owner

    job = mongodb_get_ingestion_job(UUID(_uuid_or_404(job_id)))
    if job is None or getattr(job, "owner_id", None) != str(principal.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if job.status == IngestionStatus.FLAGGED_DUPLICATE:
        owner = await asyncio.to_thread(mongodb_source_owner, job.source_id)
        if owner != str(principal.user_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


async def require_ingest_source_owner(db: PostgresClient, principal: Principal, source_id: str) -> None:
    """An ingest source belongs to the user who added it (``mongodb_source_owner``)."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_source_owner

    owner = await asyncio.to_thread(mongodb_source_owner, _uuid_or_404(source_id))
    if owner != str(principal.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


async def require_game_system_editor(principal: Principal, system_id: str) -> None:
    """Only its owner edits a game system; one in the public pool also takes an admin.

    Missing and foreign ids get the same 404. Built-in ones pass: the data layer
    refuses every change to them with its own message.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.db.mongodb import get_mongodb_client

    col = get_mongodb_client().get_collection("game_systems")
    doc = await asyncio.to_thread(
        col.find_one, {"system_id": _uuid_or_404(system_id)}, {"owner_id": 1, "is_public": 1, "is_builtin": 1}
    )
    if isinstance(doc, dict) and doc.get("is_builtin"):
        return
    if not isinstance(doc, dict) or doc.get("owner_id") != str(principal.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if doc.get("is_public") and not principal.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")


async def refuse_if_borrowed(principal: Principal, system_id: str, *, force: bool) -> None:
    """409 when taking a system away would leave other users' tables without rules."""
    if force or _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_count_game_system_borrowers

    users = await asyncio.to_thread(mongodb_count_game_system_borrowers, UUID(_uuid_or_404(system_id)))
    if users:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{users} other user(s) are using this system; they would lose its rules",
        )


async def require_system_source_readable(db: PostgresClient, principal: Principal, source_id: str) -> None:
    """A rules source is a game system, or a pack that must be the caller's.

    Another user's private system needs no refusal here: every read of one
    comes back empty, exactly like an id that does not exist.

    Play reads the id as a pack wherever one exists under it, whatever source
    type the request declared, so the id alone decides.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_get_knowledge_pack

    try:
        uid = UUID(str(source_id))
    except ValueError:
        return  # built-in systems have plain names
    if await asyncio.to_thread(mongodb_get_knowledge_pack, uid) is not None:
        await require_pack_owner(db, principal, str(uid))


async def require_pack_owner(db: PostgresClient, principal: Principal, pack_id: str) -> None:
    """Knowledge packs are rootless Mongo docs carrying ``owner_id``."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_get_knowledge_pack

    pack = mongodb_get_knowledge_pack(UUID(_uuid_or_404(pack_id)))
    if pack is None or pack.owner_id != str(principal.user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


async def require_party_owner(db: PostgresClient, principal: Principal, party_id: str) -> None:
    """Parties inherit ownership through their story's universe."""
    if _is_local_mode(principal):
        return
    from monitor_data.schemas.parties import PartyFilter
    from monitor_data.tools.neo4j_tools.parties import neo4j_list_parties

    rows = neo4j_list_parties(PartyFilter(party_id=UUID(_uuid_or_404(party_id)), limit=1))
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_story_owner(db, principal, rows[0].story_id)


async def require_proposal_owner(db: PostgresClient, principal: Principal, proposal_id: str | UUID) -> None:
    """A proposal is owned through its scene/story, ingestion job, pack, or
    promoted character. Anything else fails closed (404)."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import (
        mongodb_get_ingestion_job,
        mongodb_get_knowledge_pack,
        mongodb_get_proposed_change,
    )

    proposal = mongodb_get_proposed_change(UUID(_uuid_or_404(proposal_id)))
    if proposal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if proposal.scene_id is not None:
        await require_scene_owner(db, principal, proposal.scene_id)
        return
    if proposal.story_id is not None:
        await require_story_owner(db, principal, proposal.story_id)
        return
    source = proposal.source or ""
    if source.startswith("ingestion_job:"):
        job = mongodb_get_ingestion_job(UUID(source.split(":", 1)[1]))
        if job is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        await require_universe_owner(db, principal, job.universe_id)
        return
    if source.startswith("knowledge_pack:"):
        pack = mongodb_get_knowledge_pack(UUID(source.split(":", 1)[1]))
        if pack is None or pack.owner_id != str(principal.user_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        return
    proposer = proposal.proposer or ""
    if proposer.startswith("character_promotion:"):
        await require_character_owner(principal, proposer.split(":", 1)[1])
        return
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


async def require_lorebook_entry_owner(db: PostgresClient, principal: Principal, entry_id: str) -> None:
    """Lorebook entries are scoped by their owning character/universe."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools.lorebook_tools import mongodb_get_lorebook_entry

    entry = mongodb_get_lorebook_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_character_scope(db, principal, entry.character_id)


async def require_template_owner(db: PostgresClient, principal: Principal, template_id: str | UUID) -> Any:
    """Templates: entity templates belong to their universe; character
    templates (G-6, ``character_templates`` collection) are owner-predicated
    rootless docs. Returns the template in enforced mode, None in local mode
    (caller falls back to a direct load). Foreign/missing -> 404.
    """
    if _is_local_mode(principal):
        return None
    from monitor_data.tools.mongodb_tools.templates import mongodb_get_entity_template

    try:
        template = mongodb_get_entity_template(UUID(str(template_id)))
    except (ValueError, TypeError):
        template = None
    if template is not None:
        await require_universe_owner(db, principal, template.universe_id)
        return template
    from monitor_data.tools.mongodb_tools.character_templates import mongodb_get_character_template

    character_template = mongodb_get_character_template(str(template_id), owner_id=str(principal.user_id))
    if character_template is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return character_template


async def require_asset_id_owner(db: PostgresClient, principal: Principal, asset_id: str) -> None:
    """Generated assets authorize through their owning universe or character."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools.generated_assets import mongodb_get_generated_asset

    asset = mongodb_get_generated_asset(UUID(_uuid_or_404(asset_id)))
    if asset is None:
        # /ingest/assets/{asset_id} names an uploaded file, which carries its owner.
        from monitor_data.db.mongodb import get_mongodb_client

        upload = get_mongodb_client().get_collection("binary_assets").find_one({"_id": _uuid_or_404(asset_id)})
        if isinstance(upload, dict) and upload.get("owner_id") == str(principal.user_id):
            return
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_asset_owner(db, principal, asset)


async def require_collection_owner(
    db: PostgresClient, principal: Principal, collection_id: str | UUID, *, write: bool = False
) -> Any:
    """Prompt collections: universe-bound -> universe owner; global/builtin
    -> readable by all, writable by admins only. Returns the collection in
    enforced mode, None in local mode."""
    if _is_local_mode(principal):
        return None
    from monitor_data.tools.mongodb_tools.prompt_collections import mongodb_get_prompt_collection
    from monitor_ui.auth import require_admin

    collection = mongodb_get_prompt_collection(UUID(_uuid_or_404(collection_id)))
    if collection is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    uid = getattr(collection, "universe_id", None)
    if uid is not None:
        await require_universe_owner(db, principal, uid)
    elif write or getattr(collection, "is_builtin", False):
        await require_admin(principal)
    return collection


async def require_random_table_owner(
    db: PostgresClient, principal: Principal, table: Any, *, write: bool = False
) -> None:
    """Random tables: universe-scoped -> universe owner; global tables are
    shared for reads, admin-only for writes."""
    if _is_local_mode(principal):
        return
    from monitor_ui.auth import require_admin

    uid = getattr(table, "universe_id", None)
    if uid is not None:
        await require_universe_owner(db, principal, uid)
    elif write:
        await require_admin(principal)


async def require_random_table_id_owner(db: PostgresClient, principal: Principal, table_id: str) -> None:
    """``require_random_table_owner`` for a table named by id in a body."""
    if _is_local_mode(principal):
        return
    from monitor_data.tools.mongodb_tools import mongodb_get_random_table

    table = mongodb_get_random_table(UUID(_uuid_or_404(table_id)))
    if table is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_random_table_owner(db, principal, table)


async def require_tone_library_owner(
    db: PostgresClient, principal: Principal, library: Any, *, write: bool = False
) -> None:
    """Tone libraries: universe-bound -> universe owner; global/builtin ->
    readable by all, writable by admins only."""
    if _is_local_mode(principal):
        return
    from monitor_ui.auth import require_admin

    uid = getattr(library, "universe_id", None)
    if uid is not None:
        await require_universe_owner(db, principal, uid)
    elif write:
        await require_admin(principal)


# Parameter name -> ownership resolver. ``resource_route_guard`` consults this
# table for every path/query parameter present on the incoming request, so a
# router opts into ownership enforcement simply by mounting with the guard —
# no per-router guard code.


def _uuid_or_404(value: str | UUID) -> str:
    """Canonical UUID string, or the generic 404 for a malformed ID."""
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from None


def _universes_of_entities(entity_ids: list[str]) -> dict[str, str | None]:
    """Map Neo4j Entity ids to their universe_id (absent ids are omitted)."""
    from monitor_data.db.neo4j import get_neo4j_client

    rows = get_neo4j_client().execute_read(
        "MATCH (e:Entity) WHERE e.id IN $ids RETURN e.id AS id, e.universe_id AS uid",
        {"ids": entity_ids},
    )
    return {str(r["id"]): r["uid"] for r in rows}


async def require_entities_owner(db: PostgresClient, principal: Principal, entity_ids: Iterable[str | UUID]) -> None:
    """Every entity must exist and live in a universe the caller owns, else 404.

    All-or-nothing, so a mixed batch cannot act on (or probe for) foreign IDs.
    """
    if _is_local_mode(principal):
        return
    ids = sorted({_uuid_or_404(entity_id) for entity_id in entity_ids})
    if not ids:
        return
    universes = _universes_of_entities(ids)
    if any(universes.get(entity_id) is None for entity_id in ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    for universe_id in {str(uid) for uid in universes.values()}:
        await require_universe_owner(db, principal, universe_id)


async def require_entity_owner(db: PostgresClient, principal: Principal, entity_id: str | UUID) -> None:
    """World entities inherit ownership through their universe (plan D3)."""
    await require_entities_owner(db, principal, [entity_id])


async def _require_graph_node_owner(db: PostgresClient, principal: Principal, label: str, node_id: str) -> None:
    """Owner check for a universe-scoped Neo4j node (Fact/Axiom/Event/...).

    ``label`` is a code constant, never client input. Nodes without a
    universe_id, and missing nodes, get the generic 404.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.db.neo4j import get_neo4j_client

    rows = get_neo4j_client().execute_read(
        f"MATCH (n:{label} {{id: $id}}) RETURN n.universe_id AS uid",
        {"id": _uuid_or_404(node_id)},
    )
    uid = rows[0]["uid"] if rows else None
    if uid is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_universe_owner(db, principal, uid)


async def require_fact_owner(db: PostgresClient, principal: Principal, fact_id: str) -> None:
    await _require_graph_node_owner(db, principal, "Fact", fact_id)


async def require_axiom_owner(db: PostgresClient, principal: Principal, axiom_id: str) -> None:
    await _require_graph_node_owner(db, principal, "Axiom", axiom_id)


async def require_event_owner(db: PostgresClient, principal: Principal, event_id: str) -> None:
    await _require_graph_node_owner(db, principal, "Event", event_id)


async def require_relationship_owner(db: PostgresClient, principal: Principal, relationship_id: str) -> None:
    """Relationships inherit ownership through both endpoint entities.

    They are edges named by Neo4j's numeric id, as the relationship tools
    return them; there is no Relationship node to look up.
    """
    if _is_local_mode(principal):
        return
    from monitor_data.db.neo4j import get_neo4j_client

    if not (relationship_id.isascii() and relationship_id.isdigit() and len(relationship_id) < 19):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    rows = get_neo4j_client().execute_read(
        "MATCH (a:Entity)-[r]->(b:Entity) WHERE id(r) = $id RETURN a.id AS fid, b.id AS tid",
        {"id": int(relationship_id)},
    )
    if not rows:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_entities_owner(db, principal, [rows[0]["fid"], rows[0]["tid"]])


async def require_sheet_owner(db: PostgresClient, principal: Principal, sheet_id: str) -> None:
    """Character sheets resolve through their Neo4j entity's universe."""
    if _is_local_mode(principal):
        return
    from monitor_data.db.mongodb import get_mongodb_client

    doc = get_mongodb_client().get_collection("character_sheets").find_one({"sheet_id": _uuid_or_404(sheet_id)})
    if doc is None or not doc.get("entity_id"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    await require_entity_owner(db, principal, doc["entity_id"])


async def require_playable_character(db: PostgresClient, principal: Principal, character_id: str) -> None:
    """A playable character is either a standalone Mongo card the caller owns
    OR a Neo4j world entity living in a universe the caller owns (Play setup,
    downtime, level-up all address characters this way). Foreign/missing -> 404.
    """
    if _is_local_mode(principal):
        return
    if character_id.startswith("universe:"):
        await require_universe_owner(db, principal, character_id[len("universe:") :])
        return
    try:
        await require_character_owner(principal, character_id)
        return
    except HTTPException:
        pass
    # Not a Mongo card — try as a Neo4j entity in an owned universe.
    await require_entity_owner(db, principal, character_id)


async def require_listing_visible(db: PostgresClient, principal: Principal, listing_id: str) -> Any:
    """Marketplace listings (MP-11) are readable, not owned: published → every
    signed-in user; unlisted → its publisher; removed → admins only. Anything
    else (missing, malformed, or not visible) is the generic 404. Write rules
    live in the marketplace router. Returns the listing.
    """
    from monitor_data.schemas.marketplace import ListingStatus
    from monitor_data.tools.mongodb_tools.marketplace import mongodb_get_marketplace_listing

    try:
        lid = str(UUID(str(listing_id)))
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from None
    listing = mongodb_get_marketplace_listing(lid)
    if listing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    if principal.is_admin or _is_local_mode(principal) or listing.status == ListingStatus.PUBLISHED:
        return listing
    if listing.status == ListingStatus.UNLISTED and listing.owner_id == str(principal.user_id):
        return listing
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)


_SCOPE_RESOLVERS: dict[str, Callable[..., Awaitable[Any]]] = {
    "universe_id": require_universe_owner,
    "entity_id": require_entity_owner,
    # /entities/npcs/{npc_id}[/profile]: npc_id is a Neo4j Entity id.
    "npc_id": require_entity_owner,
    # /entities/entities/{entity_id}/link-archetype/{archetype_id}: the
    # archetype must live in a universe the caller owns too.
    "archetype_id": require_entity_owner,
    "fact_id": require_fact_owner,
    "axiom_id": require_axiom_owner,
    "event_id": require_event_owner,
    "relationship_id": require_relationship_owner,
    "sheet_id": require_sheet_owner,
    "multiverse_id": require_multiverse_owner,
    "scene_id": require_scene_owner,
    "story_id": require_story_owner,
    "character_id": require_playable_character,
    "ingestion_job_id": require_ingestion_job_owner,
    "job_id": require_ingestion_job_owner,
    "source_id": require_ingest_source_owner,
    "proposal_id": require_proposal_owner,
    "pack_id": require_pack_owner,
    "party_id": require_party_owner,
    "entry_id": require_lorebook_entry_owner,
    # G03 — Session Recorder entries (chat messages) are owned through their
    # session. Distinct param name so the guard never routes these through
    # the lorebook resolver above.
    "log_entry_id": require_session_log_entry_owner,
    "template_id": require_template_owner,
    "parent_template_id": require_template_owner,
    "asset_id": require_asset_id_owner,
    "collection_id": require_collection_owner,
    "mv_id": require_multiverse_owner,
    "conversation_id": require_conversation_owner,
    "listing_id": require_listing_visible,
}


# JSON-body keys that name an ownable resource, and how each is checked. The
# path/query guard cannot see a body, so before this a POST naming someone
# else's ``universe_id`` in its JSON passed the guard (usability test
# 2026-12-01: any user could create entities in another user's universe, read
# another user's character through the portrait route, and accept or reject
# another user's proposals). Each key is checked only where its meaning is
# unambiguous: world/pack/proposal/story/scene ids at any depth (``{"entities":
# [{"universe_id": ...}]}``, ``{"actions": [{"proposal_id": ...}]}``); entity,
# character and conversation ids only at the top level, because deeper ones
# can be free-form (an ad-hoc combatant is not a graph entity).
#
# An id that rides along with an owned ``universe_id`` counts too: handlers
# checked the world and then loaded the story, focus entity, party or parent
# template beside it unchecked, so a caller could pair their own world with
# another user's story (live mixed-ownership sweep, 2026-12-12).
#
# ``session_id`` is absent on purpose: combat sessions are keyed by (universe,
# client-chosen key), so it does not always name a stored chat session.
_BODY_ANY_DEPTH_KEYS = (
    "universe_id",
    "multiverse_id",
    "pack_id",
    "proposal_id",
    "story_id",
    "scene_id",
    "party_id",
    "parent_template_id",
    "existing_entity_id",
    "table_id",
    "subtable_id",
)
_BODY_TOP_LEVEL_KEYS = (
    "entity_id",
    "entity_ids",
    "from_id",
    "to_id",
    "focus_entity_id",
    "source_entity_id",
    "character_id",
    "character_ids",
    "persona_character_id",
    "scope_character_id",
    "conversation_id",
    "pack_ids",
    "scene_ids",
    "source_id",
    "source_ids",
    "authored_prompt_collection_id",
)
_BODY_ENTITY_KEYS = (
    "entity_id",
    "entity_ids",
    "from_id",
    "to_id",
    "focus_entity_id",
    "source_entity_id",
    "existing_entity_id",
)
_BODY_CHARACTER_KEYS = ("character_id", "character_ids", "persona_character_id", "scope_character_id")
_BODY_MAX_IDS = 500


def _collect_body_ids(body: Any) -> dict[str, set[str]]:
    """Every string id found under the watched keys, where each key is watched.

    Nothing is ever skipped: stopping at a depth or a count let a caller pad a
    body with their own ids and slip another user's id in behind them. A body
    naming more distinct ids than can be checked is refused instead.
    """
    found: dict[str, set[str]] = {}
    pending: list[tuple[Any, bool]] = [(body, True)]
    while pending:
        node, top = pending.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _BODY_ANY_DEPTH_KEYS or (top and key in _BODY_TOP_LEVEL_KEYS):
                    ids = {v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str) and v}
                    if ids:
                        found.setdefault(key, set()).update(ids)
                if isinstance(value, (dict, list)):
                    pending.append((value, False))
        elif isinstance(node, list):
            pending.extend((item, False) for item in node)
    if sum(len(ids) for ids in found.values()) > _BODY_MAX_IDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"A request can name at most {_BODY_MAX_IDS} resources",
        )
    return found


async def _guard_body_ids(request: Request, db: PostgresClient, principal: Principal) -> None:
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    if "json" not in request.headers.get("content-type", "").lower():
        return
    try:
        body = await request.json()  # cached by Starlette; the handler re-reads it
    except Exception:  # noqa: BLE001  # reason: a malformed body is the handler's 422 to report, not the guard's
        return
    found = _collect_body_ids(body)
    for universe_id in sorted(found.get("universe_id", ())):
        await require_universe_owner(db, principal, _uuid_or_404(universe_id))
    for multiverse_id in sorted(found.get("multiverse_id", ())):
        await require_multiverse_owner(db, principal, _uuid_or_404(multiverse_id))
    for pack_id in sorted(found.get("pack_id", set()) | found.get("pack_ids", set())):
        await require_pack_owner(db, principal, _uuid_or_404(pack_id))
    for proposal_id in sorted(found.get("proposal_id", ())):
        await require_proposal_owner(db, principal, _uuid_or_404(proposal_id))
    for story_id in sorted(found.get("story_id", ())):
        await require_story_owner(db, principal, _uuid_or_404(story_id))
    for scene_id in sorted(found.get("scene_id", set()) | found.get("scene_ids", set())):
        await require_scene_owner(db, principal, _uuid_or_404(scene_id))
    for source_id in sorted(found.get("source_id", set()) | found.get("source_ids", set())):
        await require_ingest_source_owner(db, principal, _uuid_or_404(source_id))
    for party_id in sorted(found.get("party_id", ())):
        await require_party_owner(db, principal, _uuid_or_404(party_id))
    for template_id in sorted(found.get("parent_template_id", ())):
        await require_template_owner(db, principal, _uuid_or_404(template_id))
    # A roll follows these into the other table, and session zero reads the
    # collection's questions aloud.
    for table_id in sorted(found.get("table_id", set()) | found.get("subtable_id", set())):
        await require_random_table_id_owner(db, principal, table_id)
    for collection_id in sorted(found.get("authored_prompt_collection_id", ())):
        await require_collection_owner(db, principal, collection_id)
    entity_ids = {v for key in _BODY_ENTITY_KEYS for v in found.get(key, ())}
    if entity_ids:
        await require_entities_owner(db, principal, entity_ids)
    for character_id in sorted({v for key in _BODY_CHARACTER_KEYS for v in found.get(key, ())}):
        await require_playable_character(db, principal, character_id)
    for conversation_id in sorted(found.get("conversation_id", ())):
        await require_conversation_owner(db, principal, conversation_id)


async def resource_route_guard(
    request: Request,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> None:
    """Common router-level guard: every route requires authentication, and any
    path/query parameter that names an ownable resource is owner-checked via
    the shared resolver table; so are universe/multiverse/entity ids in a JSON
    body (``_guard_body_ids``). Foreign or missing IDs get the same generic
    404. Auth-disabled local mode bypasses (the local admin owns legacy data).

    Usage: ``router = APIRouter(dependencies=[Depends(resource_route_guard)])``.
    """
    if _is_local_mode(principal):
        return
    params: dict[str, str] = dict(request.query_params)
    params.update(request.path_params)  # path params win over query params
    for name, resolve in _SCOPE_RESOLVERS.items():
        raw = params.get(name)
        if raw is not None:
            await resolve(db, principal, raw)
    await _guard_body_ids(request, db, principal)
