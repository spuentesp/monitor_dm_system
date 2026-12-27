"""
Chat router — session management, message routing, and WebSocket streaming.

Delegates to sibling modules:
  chat_schemas    — Pydantic request/response models
  chat_persistence — MongoDB session/message I/O
  chat_game_system — game system doc resolution
  chat_support    — shared helpers (messages, tones, OOC detection)
  chat_ws         — WebSocket subscriber registry & fanout
  chat_opening    — story/scene bootstrap & GM opening messages
  chat_loops      — turn runners (pre-play, world architect, scene loop)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from monitor_data.db.postgres import PostgresClient, get_postgres_client
from monitor_data.usage import QuotaExceededError
from monitor_ui.auth import (
    Principal,
    get_current_user,
    get_current_ws_principal,
    get_postgres,
    resolve_principal,
    is_local_mode,
    usage_quota_guard,
)
from monitor_ui.config import get_settings
from monitor_ui.ownership import (
    require_character_owner,
    require_chat_session_owner,
    require_pack_owner,
    require_playable_character,
    require_scene_owner,
    require_story_owner,
    require_system_source_readable,
    require_universe_owner,
    resource_route_guard,
)
from monitor_agents.dspy_runtime import stream_callback_var
from monitor_agents.utils.world_language import bind_world
from monitor_agents.loops.preplay_finalize import finalize_preplay
from monitor_agents.loops.preplay_orchestrator import (
    start_character_interview,
    start_story_agreements,
)
from monitor_agents.loops.preplay_support import confirms_agreements

from .chat_game_system import (
    _GSR_AVAILABLE,
)
from .chat_game_system import (
    get_benchmark_config as _get_benchmark_config,
)
from .chat_game_system import (
    resolve_universe_system_binding as _resolve_universe_system_binding,
)
from .chat_game_system import (
    session_game_system_doc as _session_game_system_doc,
)

from .chat_loops import (
    get_conversation_loop as _get_conversation_loop,
)
from .chat_loops import (
    pop_character_creation_loop as _pop_char_creation_loop,
)
from .chat_loops import (
    pop_conversation_loop as _pop_conversation_loop,
)
from .chat_loops import (
    pop_scene_loop as _pop_scene_loop,
)
from .chat_loops import (
    pop_session_zero_loop as _pop_session_zero_loop,
)
from .chat_loops import (
    await_world_advance as _await_world_advance,
)
from .chat_loops import (
    run_end_scene as _run_end_scene,
)
from .chat_loops import (
    world_status as _world_status,
)
from .chat_loops import (
    run_preplay_turn as _run_preplay_turn,
)
from .chat_loops import (
    run_scene_turn as _run_scene_turn,
)
from .chat_loops import (
    run_world_architect_turn as _run_world_architect_turn,
)

# reason: chat_opening.py re-exports bootstrap_story_scene (with a noqa F401 marker on the source import) without declaring __all__; mypy's --no-implicit-reexport rejects the access
from .chat_opening import (  # type: ignore
    bootstrap_story_scene as _bootstrap_story_scene,
)
from .chat_opening import (
    build_gm_opening as _build_gm_opening,
)
from .chat_persistence import (
    db_delete_messages,
    db_load_messages,
    db_load_sessions,
    db_save_message,
    db_save_session,
    ensure_sessions_loaded,
    purge_chat_runtime_cache,
)
from .chat_schemas import (
    Message,
    MessageSend,
    RewindResponse,
    Session,
    SessionCreate,
    SessionPatch,
    SessionStateResponse,
    WrapUpCanonItem,
    WrapUpDigest,
)
from .chat_support import (
    VALID_TONES as _VALID_TONES,
)
from .chat_support import (
    as_uuid,
    build_session_state_payload,
    handle_tone_command,
    make_gm_message,
    make_player_message,
    make_system_message,
    now_iso,
)
from .chat_ws import (
    _WS_FANOUT_TASKS,
    _WS_SUBSCRIBERS,
    _WS_TOKEN_DELAY_SECONDS,
    fanout_completed_gm_message,
    fanout_event,
)
from .chat_ws import (
    register as ws_register,
)
from .chat_ws import (
    send_payload as _send_ws_payload,
)
from .chat_ws import (
    unregister as ws_unregister,
)

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(resource_route_guard)])
# The chat WebSocket lives on its own router: HTTP guard dependencies are
# injected with Request and would close a handshake with an HTTP status, so
# the socket keeps its route-level get_current_ws_principal dependency.
ws_router = APIRouter()

# ---------------------------------------------------------------------------
# Optional layer imports (graceful degradation)
# ---------------------------------------------------------------------------

try:
    from monitor_agents.loops.world_building_loop import WorldBuildingLoop

    _WORLD_ARCHITECT_AVAILABLE = True
except Exception:  # noqa: BLE001  # reason: optional dependency import: feature disabled on failure
    _WORLD_ARCHITECT_AVAILABLE = False

try:
    from monitor_agents.utils.db_readers import run_sync_read as _run_sync_read
    from monitor_data.schemas.proposed_changes import ProposedChangeFilter
    from monitor_data.tools.mongodb_tools import mongodb_list_proposed_changes

    _WRAP_UP_READS_AVAILABLE = True
except Exception:  # noqa: BLE001  # reason: optional dependency import: feature disabled on failure
    _WRAP_UP_READS_AVAILABLE = False

# Rewind (UX-6) reads/updates proposals through the data-layer tools only —
# never Neo4j (CanonKeeper rule). Imports its own copies of the seams so the
# wrap-up block's fate can't leave rewind half-defined; when anything here
# fails, rewind fails closed with a readable 503 instead of skipping the
# canon gate.
try:
    from monitor_agents.utils.db_readers import run_sync_read as _rewind_run_read
    from monitor_data.schemas.base import ProposalStatus
    from monitor_data.schemas.proposed_changes import (
        DecisionMetadata,
        ProposedChangeFilter as _RewindProposedChangeFilter,
        ProposedChangeUpdate,
    )
    from monitor_data.tools.mongodb_tools import (
        mongodb_list_proposed_changes as _rewind_list_proposed_changes_tool,
    )
    from monitor_data.tools.mongodb_tools import mongodb_update_proposed_change

    _REWIND_PROPOSALS_AVAILABLE = True
except Exception:  # noqa: BLE001  # reason: optional dependency import: rewind fails closed on failure
    _REWIND_PROPOSALS_AVAILABLE = False

# ---------------------------------------------------------------------------
# In-process write-through cache
# ---------------------------------------------------------------------------
# reason: `dict` is the bare generic missing type parameters; in-process sessions cache holds heterogeneous per-session dict shapes (mode/title/ids/timestamps)
class _SessionStore(dict):  # type: ignore[type-arg]
    """The sessions cache. Reading a session binds its world for the request.

    Every play flow starts by reading its session here, so what the agents
    write afterwards is in that world's language (P-8).
    """

    def get(self, key: Any, default: Any = None) -> Any:
        session = super().get(key, default)
        _bind_session_world(session)
        return session

    def __getitem__(self, key: Any) -> Any:
        session = super().__getitem__(key)
        _bind_session_world(session)
        return session


def _bind_session_world(session: Any) -> None:
    if isinstance(session, dict):
        bind_world(session.get("universe_id") or session.get("world_id"))


_SESSIONS: dict[str, dict] = _SessionStore()  # type: ignore
# reason: `list[dict]` is the bare generic missing type parameters; in-process messages cache holds per-session message lists with heterogeneous metadata shapes
_MESSAGES: dict[str, list[dict]] = {}  # type: ignore
_MESSAGES_MAX = 50
_SESSIONS_LOADED_FROM_DB: bool = False


# ---------------------------------------------------------------------------
# Cache eviction
# ---------------------------------------------------------------------------


def _evict_messages_cache() -> None:
    while len(_MESSAGES) > _MESSAGES_MAX:
        oldest = next(iter(_MESSAGES))
        del _MESSAGES[oldest]


def invalidate_messages_cache(session_id: str) -> None:
    """Drop the in-process message cache for a session.

    G03 (CF-1 amendment): the GM's entry edit/strike/undo routes in
    ``gm_tools`` write the transcript through the data-layer tools, so this
    cache must be evicted or the next ``GET .../messages`` would serve the
    pre-correction copy.
    """
    _MESSAGES.pop(session_id, None)


# ---------------------------------------------------------------------------
# Turn in-flight tracking (UX-6 rewind guard)
# ---------------------------------------------------------------------------
# A turn counts as in flight from the moment a player request/frame is
# accepted until the exchange it produces has been fully persisted. Rewind
# answers 409 while any turn for the session runs, so it can never excise a
# half-written exchange. WebSocket marks are keyed per socket and cleared
# idempotently: a frame ending through any path (success, error, break,
# disconnect) clears exactly one mark.

# session_id -> number of turns currently running (REST sends + WS frames)
_TURN_IN_FLIGHT: dict[str, int] = {}
# id(websocket) -> session_id while that socket is inside a frame
_WS_FRAME_OWNER: dict[int, str] = {}


def _begin_turn(session_id: str) -> None:
    _TURN_IN_FLIGHT[session_id] = _TURN_IN_FLIGHT.get(session_id, 0) + 1


def _end_turn(session_id: str) -> None:
    count = _TURN_IN_FLIGHT.get(session_id, 0) - 1
    if count > 0:
        _TURN_IN_FLIGHT[session_id] = count
    else:
        _TURN_IN_FLIGHT.pop(session_id, None)


def _begin_ws_frame(websocket: WebSocket, session_id: str) -> None:
    _WS_FRAME_OWNER[id(websocket)] = session_id
    _begin_turn(session_id)


def _end_ws_frame(websocket: WebSocket) -> None:
    session_id = _WS_FRAME_OWNER.pop(id(websocket), None)
    if session_id is not None:
        _end_turn(session_id)


def turn_in_flight(session_id: str) -> bool:
    """True while any REST send or WS frame is still producing a turn."""
    return _TURN_IN_FLIGHT.get(session_id, 0) > 0


# ---------------------------------------------------------------------------
# Thin helpers (kept for backward-compat with tests that monkeypatch them)
# ---------------------------------------------------------------------------


def _now() -> str:
    return now_iso()


def _make_system_msg(session_id: str, content: str) -> dict[str, Any]:
    return make_system_message(session_id, content)


# reason: `metadata: dict | None` — `dict` is the bare generic missing type parameters; helper accepts an untyped metadata dict and forwards it unchanged
def _make_gm_msg(session_id: str, content: str, metadata: dict | None = None) -> dict[str, Any]:  # type: ignore
    # Defense in depth: chat_loops.run_scene_turn already strips entity
    # tags before returning, but the WS path in this module splits the
    # narrative on words BEFORE that strip (see chat.py around the
    # streaming-token loop). Stripping here as well catches any path
    # that bypassed chat_loops — including the test mock, which patches
    # _run_scene_turn at this module's namespace. The strip is
    # idempotent on already-stripped text, so a double strip is a no-op.
    # See monitor_agents.loops.scene_support.strip_entity_tags for the
    # canonical implementation; the regex must stay in lockstep.
    from monitor_agents.loops.scene_support import strip_entity_tags

    content = strip_entity_tags(content or "")
    return make_gm_message(session_id, content, metadata)


# ---------------------------------------------------------------------------
# MongoDB persistence wrappers (monkeypatched by tests)
# ---------------------------------------------------------------------------


def _db_save_session(session: dict[str, Any]) -> None:
    db_save_session(session)


def _db_load_sessions() -> list[dict[str, Any]]:
    return db_load_sessions()


def _db_save_message(msg: dict[str, Any]) -> None:
    db_save_message(msg)


def _db_load_messages(session_id: str) -> list[dict[str, Any]]:
    return db_load_messages(session_id)


def _db_delete_messages(session_id: str, message_ids: list[str]) -> int:
    return db_delete_messages(session_id, message_ids)


def _ensure_sessions_loaded() -> None:
    global _SESSIONS_LOADED_FROM_DB
    _SESSIONS_LOADED_FROM_DB = ensure_sessions_loaded(
        _SESSIONS,
        loaded_from_db=_SESSIONS_LOADED_FROM_DB,
    )


def _build_session_state(session_id: str) -> SessionStateResponse:
    from fastapi import HTTPException

    _ensure_sessions_loaded()
    if session_id not in _MESSAGES:
        loaded = _db_load_messages(session_id)
        if loaded:
            _MESSAGES[session_id] = loaded
            _evict_messages_cache()

    session = _SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    messages = _MESSAGES.get(session_id, [])
    payload = build_session_state_payload(session, messages)
    return SessionStateResponse(
        session=Session(**session, message_count=len(messages)),
        **payload,
    )


def _handle_tone_command(content: str, session_id: str) -> tuple[str, dict[str, Any]] | None:
    return handle_tone_command(
        content,
        session_id=session_id,
        sessions=_SESSIONS,
        save_session=_db_save_session,
        now_fn=_now,
    )


# ===========================================================================
# REST endpoints
# ===========================================================================


@router.get("", response_model=list[Session])
async def list_sessions(principal: Principal = Depends(get_current_user)) -> list[Session]:
    _ensure_sessions_loaded()
    # Owner-scoped listing: in auth-disabled local mode the local account owns
    # all (legacy) sessions; otherwise only sessions stamped with owner_id.
    owner_filter = None if is_local_mode(principal) else str(principal.user_id)
    return [
        Session(
            id=sid,
            title=s.get("title", ""),
            mode=s.get("mode", "gm"),
            multiverse_id=s.get("multiverse_id"),
            multiverse_label=s.get("multiverse_label"),
            universe_id=s.get("universe_id"),
            universe_label=s.get("universe_label"),
            world_id=s.get("world_id"),
            character_id=s.get("character_id"),
            speaker_character_id=s.get("speaker_character_id"),
            speaker_label=s.get("speaker_label"),
            controlled_character_ids=s.get("controlled_character_ids", []),
            system_id=s.get("system_id"),
            pack_id=s.get("pack_id"),
            system_source_type=s.get("system_source_type"),
            system_source_id=s.get("system_source_id"),
            system_label=s.get("system_label"),
            benchmark_id=s.get("benchmark_id"),
            benchmark_label=s.get("benchmark_label"),
            tone=s.get("tone", "dramatic"),
            play_mode=s.get("play_mode", "narrative"),
            chat_mode=s.get("chat_mode", "ic"),
            scene_id=s.get("scene_id"),
            story_id=s.get("story_id"),
            phase=s.get("phase", "awaiting_character"),
            created_at=s.get("created_at") or _now(),
            updated_at=s.get("updated_at") or _now(),
            message_count=len(_MESSAGES.get(sid, [])),
            recap_text=s.get("recap_text"),
            wrapped_up_at=s.get("wrapped_up_at"),
            archived=s.get("archived"),
        )
        for sid, s in _SESSIONS.items()
        if owner_filter is None or s.get("owner_id") == owner_filter
    ]


@router.get("/benchmarks", dependencies=[Depends(get_current_user)])
async def list_playtest_benchmarks() -> list[dict[str, Any]]:
    try:
        from monitor_data.defaults.playtest_benchmarks import (
            resolve_playtest_benchmarks,
        )

        return await asyncio.to_thread(resolve_playtest_benchmarks, include_scripted_turns=True)
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in list_playtest_benchmarks)
        logger.debug("list_playtest_benchmarks failed: %s", exc)
        return []


@router.post("", response_model=Session, status_code=201)
async def create_session(
    body: SessionCreate,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> Session:
    sid = str(uuid.uuid4())
    now = _now()
    benchmark = _get_benchmark_config(body.benchmark_id)
    provided_fields = set(getattr(body, "model_fields_set", set()))

    title = body.title
    mode = body.mode
    tone = body.tone
    play_mode = body.play_mode
    system_id = body.system_id
    pack_id = body.pack_id
    system_source_type = body.system_source_type
    system_source_id = body.system_source_id or body.pack_id
    system_label = body.system_label
    benchmark_label = body.benchmark_label

    if benchmark:
        if "title" not in provided_fields and benchmark.get("session_title"):
            title = str(benchmark["session_title"])
        if "mode" not in provided_fields and benchmark.get("mode"):
            mode = str(benchmark["mode"])
        if "tone" not in provided_fields and benchmark.get("tone"):
            tone = str(benchmark["tone"])
        if "play_mode" not in provided_fields and benchmark.get("play_mode"):
            play_mode = str(benchmark["play_mode"])
        if "system_id" not in provided_fields and benchmark.get("resolved_system_id"):
            system_id = str(benchmark["resolved_system_id"])
        if "system_label" not in provided_fields and benchmark.get("resolved_system_name"):
            system_label = str(benchmark["resolved_system_name"])
        if "benchmark_label" not in provided_fields and benchmark.get("name"):
            benchmark_label = str(benchmark["name"])

    universe_id = body.universe_id or body.world_id
    if universe_id:
        # The session's universe must belong to the caller (foreign → 404).
        await require_universe_owner(db, principal, universe_id)
        binding = _resolve_universe_system_binding(universe_id)
        if "system_id" not in provided_fields and not system_id and binding.get("system_id"):
            system_id = str(binding["system_id"])
        if "system_source_type" not in provided_fields and not system_source_type and binding.get("system_source_type"):
            system_source_type = str(binding["system_source_type"])
        if "system_source_id" not in provided_fields and not system_source_id and binding.get("system_source_id"):
            system_source_id = str(binding["system_source_id"])
        if (
            "pack_id" not in provided_fields
            and not pack_id
            and binding.get("system_source_type") == "pack_embedded"
            and binding.get("system_source_id")
        ):
            pack_id = str(binding["system_source_id"])
        if "system_label" not in provided_fields and not system_label and binding.get("system_name"):
            system_label = str(binding["system_name"])

    if pack_id and not system_source_type:
        system_source_type = "pack_embedded"
    if pack_id and not system_source_id:
        system_source_id = str(pack_id)
    if system_id and not system_source_type:
        system_source_type = "generic_library"
    if system_id and not system_source_id:
        system_source_id = str(system_id)
    if system_source_type == "pack_embedded" and not pack_id and system_source_id:
        pack_id = str(system_source_id)

    # Body-referenced characters/persona/pack must belong to the caller
    # (foreign → generic 404; the session would otherwise leak them).
    # Characters may be standalone cards OR Neo4j entities in an owned
    # universe (Play setup picks from Neo4j).
    char_ids = {
        body.character_id,
        body.speaker_character_id,
        body.selected_character_id,
        *body.controlled_character_ids,
    }
    for cid in char_ids - {None}:
        await require_playable_character(db, principal, cid)  # type: ignore[arg-type]
    if body.persona_id:
        await require_character_owner(principal, body.persona_id)
    if pack_id:
        await require_pack_owner(db, principal, pack_id)
    # These ride along with an owned pack, and either one is loaded as a pack.
    for source_id in {system_source_id, system_id} - {None, "", pack_id}:
        await require_system_source_readable(db, principal, str(source_id))
    if body.story_id:
        await require_story_owner(db, principal, body.story_id)
    if body.scene_id:
        await require_scene_owner(db, principal, body.scene_id)

    speaker_character_id = body.speaker_character_id or body.character_id
    controlled = body.controlled_character_ids or ([body.character_id] if body.character_id else [])

    session: dict[str, Any] = {
        "id": sid,
        "owner_id": str(principal.user_id),
        "title": title,
        "mode": mode,
        "multiverse_id": body.multiverse_id,
        "multiverse_label": body.multiverse_label,
        "universe_id": universe_id,
        "universe_label": body.universe_label,
        "world_id": universe_id,
        "character_id": body.character_id,
        "speaker_character_id": speaker_character_id,
        "speaker_label": body.speaker_label,
        "persona_id": body.persona_id,
        "controlled_character_ids": controlled,
        "system_id": system_id,
        "pack_id": pack_id,
        "system_source_type": system_source_type,
        "system_source_id": system_source_id,
        "system_label": system_label,
        "benchmark_id": body.benchmark_id,
        "benchmark_label": benchmark_label,
        "tone": tone,
        "story_premise": body.story_premise,
        "gm_profile_id": body.gm_profile_id,
        "play_mode": play_mode,
        "chat_mode": body.chat_mode,
        "scene_id": body.scene_id,
        "story_id": body.story_id,
        "selected_character_id": body.selected_character_id,
        "authored_prompt_collection_id": body.authored_prompt_collection_id,
        "created_at": now,
        "updated_at": now,
    }

    story_id: str | None = None
    scene_id: str | None = None
    bootstrap_error: str | None = None

    # Captured BEFORE _bootstrap_story_scene runs: that function returns a
    # non-None story_id whether it just created one for a brand-new session
    # OR reused an existing one, so it can't itself distinguish "new" from
    # "resuming." body.story_id (the raw client-supplied value) is the only
    # reliable signal that this session is meant to continue an existing
    # story rather than start one -- see PLAY_AND_FORGE_DIRECTION.md S5.
    is_resume = bool(body.story_id)
    defer_autonomous_preplay = mode == "autonomous_gm" and not is_resume

    if body.mode != "world_architect" and not defer_autonomous_preplay:
        story_id, scene_id, bootstrap_error = _bootstrap_story_scene(session)
        session["story_id"] = story_id
        session["scene_id"] = scene_id

    # A player who selected an existing character at setup binds it directly
    # (the "select" half of select-or-create) and skips Session Zero.
    if body.selected_character_id and not session.get("character_id"):
        session["character_id"] = body.selected_character_id
        session["speaker_character_id"] = body.selected_character_id
        if body.selected_character_id not in session["controlled_character_ids"]:
            session["controlled_character_ids"].append(body.selected_character_id)

    if body.mode == "world_architect" or is_resume:
        session["phase"] = "active_play"
    elif defer_autonomous_preplay:
        session["phase"] = "session_zero" if session.get("character_id") else "character_interview"
    elif body.character_id or body.controlled_character_ids or body.selected_character_id:
        session["phase"] = "active_play"
    else:
        # Preserve the existing GM-assistant setup behavior.
        session["phase"] = "awaiting_character"

    _SESSIONS[sid] = session
    _db_save_session(session)

    # Build opening messages
    messages: list[dict[str, Any]] = []

    if body.mode == "world_architect":
        context_lines = []
        if body.multiverse_label:
            context_lines.append(f"Setting: **{body.multiverse_label}**")
        if body.universe_label:
            context_lines.append(f"Universe: **{body.universe_label}**")

        messages.append(
            _make_system_msg(
                sid,
                "\n".join(
                    [
                        "Session started in **World Architect** mode.",
                        *context_lines,
                        "World Architect: **ready** — describe your world to begin building.",
                    ]
                ),
            )
        )

        if _WORLD_ARCHITECT_AVAILABLE and as_uuid(universe_id):
            try:
                loop = WorldBuildingLoop(
                    session_id=sid,
                    universe_id=as_uuid(universe_id),
                    multiverse_id=as_uuid(body.multiverse_id),
                )
                welcome = await loop.run(user_input="", conversation_history=[])
                welcome_text = welcome.get("response_text", "")
                if welcome_text:
                    messages.append(_make_gm_msg(sid, welcome_text, {"type": "world_architect_welcome"}))
            except Exception:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in create_session)
                messages.append(
                    _make_gm_msg(
                        sid,
                        "Welcome to the **World Architect**! Describe your world — "
                        "its genre, tone, key factions, geography, or anything else — "
                        "and I'll help you build it piece by piece.",
                        {"type": "world_architect_welcome"},
                    )
                )
        else:
            messages.append(
                _make_gm_msg(
                    sid,
                    "Welcome to the **World Architect**! Describe your world — "
                    "its genre, tone, key factions, geography, or anything else — "
                    "and I'll help you build it piece by piece.\n\n"
                    "You can also upload documents via the **Ingest** tab to extract lore automatically.",
                    {"type": "world_architect_welcome"},
                )
            )
    else:
        if defer_autonomous_preplay:
            system_doc = _session_game_system_doc(session)
            if session.get("character_id"):
                gm_text, gm_meta = await start_story_agreements(
                    sid,
                    session,
                    system_doc=system_doc,
                )
            else:
                from .chat_opening import fetch_opening_hook

                lore_data = await fetch_opening_hook(session)
                gm_text, gm_meta = await start_character_interview(
                    sid,
                    session,
                    system_doc=system_doc,
                    world_lore=(lore_data.get("axioms", []) + lore_data.get("facts", [])),
                )
            _db_save_session(session)
        else:
            gm_text, gm_meta = await _build_gm_opening(
                sid,
                session,
                session_game_system_doc=_session_game_system_doc,
                is_resume=is_resume,
            )
        messages.append(_make_gm_msg(sid, gm_text, gm_meta))

    _MESSAGES[sid] = messages
    _evict_messages_cache()
    for msg in messages:
        _db_save_message(msg)

    return Session(**session, message_count=len(messages))


@router.get("/{session_id}/state", response_model=SessionStateResponse)
async def get_session_state(session_id: str, principal: Principal = Depends(get_current_user)) -> SessionStateResponse:
    await require_chat_session_owner(principal, session_id)
    return _build_session_state(session_id)


@router.get("/{session_id}/messages", response_model=list[Message])
async def get_messages(session_id: str, principal: Principal = Depends(get_current_user)) -> list[Message]:
    await require_chat_session_owner(principal, session_id)
    if session_id not in _MESSAGES:
        loaded = _db_load_messages(session_id)
        if loaded:
            _MESSAGES[session_id] = loaded
            _evict_messages_cache()
    return [Message(**m) for m in _MESSAGES.get(session_id, [])]


@router.get("/{session_id}/recap")
async def get_session_recap(session_id: str, principal: Principal = Depends(get_current_user)) -> dict[str, Any]:
    await require_chat_session_owner(principal, session_id)
    """
    Generate a "Story So Far" narrative recap for the session's active story.

    Calls RecapAgent which synthesizes the story outline, completed scenes,
    and high-magnitude facts from Neo4j into a prose summary. Sessions that
    have been wrapped up (P1.4) return their persisted recap artifact
    instead of regenerating.
    """
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")

    story_id = session.get("story_id")
    universe_id = session.get("universe_id") or session.get("world_id")

    persisted_recap = session.get("recap_text")
    if persisted_recap:
        return {
            "recap": persisted_recap,
            "story_id": story_id,
            "universe_id": universe_id,
            "persisted": True,
        }

    if not story_id or not universe_id:
        return {
            "recap": "No story is active yet. Start playing to build history.",
            "story_id": story_id,
            "universe_id": universe_id,
        }

    try:
        from monitor_agents.recap.agent import RecapAgent

        agent = RecapAgent()
        recap_text = await agent.generate_recap(
            story_id=uuid.UUID(story_id),
            universe_id=uuid.UUID(universe_id),
            tone_context="Evocative narrative summary for the player.",
        )
        if not recap_text or len(recap_text.strip()) < 20:
            recap_text = "The story is just beginning. Every legend starts with a first step."
    except ImportError:
        recap_text = "The recap engine is not available right now."
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in get_session_recap)
        logger.warning("RecapAgent endpoint failed (session=%s): %s", session_id, exc)
        recap_text = "I couldn't gather the story threads right now. Try again later."

    return {
        "recap": recap_text,
        "story_id": story_id,
        "universe_id": universe_id,
    }


def _canon_item_label(content: dict[str, Any], change_type: str) -> str:
    """Best-effort human-readable label for a proposed change's content."""
    for key in ("description", "name", "title", "text", "summary", "content"):
        value = content.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return change_type.replace("_", " ")


@router.post(
    "/{session_id}/wrap-up",
    response_model=WrapUpDigest,
    dependencies=[Depends(usage_quota_guard)],
)
async def wrap_up_session(session_id: str, principal: Principal = Depends(get_current_user)) -> WrapUpDigest:
    await require_chat_session_owner(principal, session_id)
    """
    Guided end-of-session wrap-up for gm_assistant recordings (P1.3).

    One click sequences: scene-end canonization (if the scene is still open),
    the RecapAgent recap, the CanonKeeper decision tally for the capture
    story, open plot threads, and a next-session prep teaser. The recap is
    persisted onto the session doc (P1.4) so later reads skip the LLM.
    """
    from fastapi import HTTPException

    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if session.get("mode") != "gm_assistant":
        raise HTTPException(
            status_code=409,
            detail="Wrap-up is only available for gm_assistant (recording) sessions.",
        )

    story_id = session.get("story_id")
    universe_id = session.get("universe_id") or session.get("world_id")

    # Rewind guard (UX-6): wrap-up canonizes, recaps and rewrites the
    # session doc — rewind answers 409 for the whole operation.
    _begin_turn(session_id)
    try:
        return await _execute_wrap_up(session_id, session, story_id, universe_id)
    finally:
        _end_turn(session_id)


async def _execute_wrap_up(
    session_id: str,
    session: dict[str, Any],
    story_id: Any,
    universe_id: Any,
) -> WrapUpDigest:
    """Run the wrap-up steps (P1.3) — the body of ``wrap_up_session``.

    Split out so the endpoint can hold the turn in-flight mark (rewind
    guard) around the whole operation.
    """
    # The digest reads the world after the last scene's move (M-36).
    await _await_world_advance(session_id, session, _db_save_session)
    # 1. Canonize first so the digest reflects the final decision state.
    if session.get("phase") != "scene_ended":
        await _run_end_scene(
            session_id,
            session,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
            db_load_messages=_db_load_messages,
            bootstrap_story_scene=_bootstrap_story_scene,
        )

    # 2-4 + CF-12 run concurrently (L3, LATENCY_OPTIMIZATION_PLAN.md): the
    # recap, the canon tally, the prep teaser and the arc-recap refresh are
    # independent — none needs another's output — so they share one critical
    # path instead of four serial LLM/DB calls. Each step keeps its own
    # failure fallback so one failing step cannot fail the wrap-up.

    async def _recap_step() -> str:
        if not (story_id and universe_id):
            return ""
        try:
            from monitor_agents.recap.agent import RecapAgent

            agent = RecapAgent()
            return await agent.generate_recap(
                story_id=uuid.UUID(story_id),
                universe_id=uuid.UUID(universe_id),
                tone_context="Evocative narrative summary for the GM.",
            )
        except ImportError:
            return "The recap engine is not available right now."
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in wrap_up_session)
            logger.warning("Wrap-up recap failed (session=%s): %s", session_id, exc)
            return "I couldn't gather the story threads right now."

    async def _canon_step() -> tuple[int, int, int, list[WrapUpCanonItem]]:
        accepted = rejected = pending = 0
        canon_items: list[WrapUpCanonItem] = []
        if story_id and _WRAP_UP_READS_AVAILABLE:
            try:
                # reason: `resp` would need an explicit annotation because `_run_sync_read`'s `func` is typed as bare `callable` (not Callable), so mypy cannot infer the return at the call site
                resp = await _run_sync_read(  # type: ignore
                    mongodb_list_proposed_changes,
                    ProposedChangeFilter(story_id=uuid.UUID(story_id), limit=1000),
                )
                for proposal in resp.proposed_changes:
                    status = proposal.status.value
                    if status == "accepted":
                        accepted += 1
                    elif status == "rejected":
                        rejected += 1
                    else:
                        pending += 1
                    canon_items.append(
                        WrapUpCanonItem(
                            proposal_id=str(proposal.proposal_id),
                            change_type=proposal.change_type.value,
                            status=status,
                            label=_canon_item_label(proposal.content, proposal.change_type.value),
                        )
                    )
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in wrap_up_session)
                logger.warning("Wrap-up canon tally failed (session=%s): %s", session_id, exc)
        return accepted, rejected, pending, canon_items

    async def _prep_step() -> tuple[list[str], Any]:
        open_threads: list[str] = []
        next_prep: Any = None
        if story_id and universe_id:
            try:
                from monitor_agents.plot_hooks import PlotHookAgent

                prep_agent = PlotHookAgent()
                next_prep = await prep_agent.generate_session_prep(uuid.UUID(universe_id), uuid.UUID(story_id))
                open_threads = list(next_prep.open_threads)
            except ImportError:
                logger.debug("PlotHookAgent unavailable for wrap-up (session=%s)", session_id)
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in wrap_up_session)
                logger.warning("Wrap-up session prep failed (session=%s): %s", session_id, exc)
        return open_threads, next_prep

    async def _arc_recap_step() -> None:
        # CF-12: auto-refresh the campaign-level arc recap on session wrap-up
        # (best-effort — a failure here must not fail the wrap-up).
        if story_id and universe_id:
            try:
                from monitor_agents.recap.agent import RecapAgent

                await RecapAgent().generate_arc_recap(
                    story_id=uuid.UUID(story_id),
                    universe_id=uuid.UUID(universe_id),
                )
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in wrap_up_session)
                logger.warning("Wrap-up arc recap refresh failed (session=%s): %s", session_id, exc)

    recap_text, (accepted, rejected, pending, canon_items), (open_threads, next_prep), _arc = await asyncio.gather(
        _recap_step(), _canon_step(), _prep_step(), _arc_recap_step()
    )
    if not recap_text or len(recap_text.strip()) < 20:
        recap_text = "The story is just beginning. Every legend starts with a first step."

    # 5. Persist the wrap-up artifacts onto the session doc (P1.4).
    now = _now()
    session["recap_text"] = recap_text
    session["wrapped_up_at"] = now
    session["updated_at"] = now
    _db_save_session(session)

    return WrapUpDigest(
        recap=recap_text,
        accepted=accepted,
        rejected=rejected,
        pending=pending,
        canon_items=canon_items,
        open_threads=open_threads,
        next_prep=next_prep,
    )


@router.post(
    "/{session_id}/greet",
    response_model=Message,
    dependencies=[Depends(usage_quota_guard)],
)
async def greet_character(
    session_id: str,
    character_id: str,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> Message:
    await require_chat_session_owner(principal, session_id)
    await require_playable_character(db, principal, character_id)
    """
    Bootstrap a session with a character greeting.
    Creates a 'character' role message using the character's first_message.
    """
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")

    from .character_storage import get_character

    char = get_character(character_id)
    if not char or char.get("status") == "retconned":
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Character not found")

    msgs = _MESSAGES.setdefault(session_id, [])

    # Idempotency check
    for m in msgs:
        if (
            m.get("metadata", {}).get("character_id") == character_id
            and m.get("metadata", {}).get("type") == "first_message"
        ):
            return Message(**m)

    content = char.get("first_message") or f"Hello, I am {char['name']}."

    gm_msg = make_gm_message(
        session_id,
        content,
        metadata={
            "character_id": character_id,
            "character_name": char["name"],
            "type": "first_message",
        },
    )
    # The test expects role='character'
    gm_msg["role"] = "character"

    msgs.append(gm_msg)
    db_save_message(gm_msg)

    asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
    return Message(**gm_msg)


async def _begin_story_intent(session: dict[str, Any], content: str) -> bool:
    """True when a chat message should trigger the same path as Begin Story.

    Mirrors ``begin_story``'s own guards: only while Session Zero agreements
    are awaiting confirmation. Without this, typing "begin story" in chat was
    swallowed by the story-agreements loop as a *revision* and the summary
    was re-presented endlessly.
    """
    if session.get("phase") != "session_zero" or session.get("preplay_finalized_at"):
        return False
    agreements = session.get("story_agreements")
    if not isinstance(agreements, dict) or agreements.get("confirmed"):
        return False
    return await confirms_agreements(content, agreements)


@router.post(
    "/{session_id}/begin",
    response_model=Message,
    dependencies=[Depends(usage_quota_guard)],
)
async def begin_story(session_id: str, principal: Principal = Depends(get_current_user)) -> Message:
    await require_chat_session_owner(principal, session_id)
    """Confirm Session Zero and create the first in-fiction narration once."""
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    msgs = _MESSAGES.setdefault(session_id, [])
    if session.get("preplay_finalized_at"):
        for message in msgs:
            metadata = message.get("metadata") or {}
            if metadata.get("type") == "gm_opening" and metadata.get("preplay_finalized"):
                return Message(**message)
        raise HTTPException(status_code=409, detail="Story was already begun")

    if session.get("phase") != "session_zero":
        raise HTTPException(status_code=409, detail="Session Zero is not awaiting Begin Story")
    agreements = session.get("story_agreements")
    if not isinstance(agreements, dict) or agreements.get("confirmed"):
        raise HTTPException(status_code=409, detail="Session Zero agreements are incomplete")

    system_doc = _session_game_system_doc(session)
    try:
        narrative, metadata = await finalize_preplay(session, system_doc=system_doc)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("begin_story failed for %s", session_id)
        raise HTTPException(status_code=500, detail="Could not begin the story") from exc
    # The router's session reference and the dict finalize_preplay mutated are
    # the same object; re-store it so concurrent reads see the latest state.
    _SESSIONS[session_id] = session

    session["updated_at"] = _now()
    _db_save_session(session)
    gm_msg = _make_gm_msg(session_id, narrative, metadata)
    msgs.append(gm_msg)
    _db_save_message(gm_msg)
    asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
    return Message(**gm_msg)


@router.post(
    "/{session_id}/send",
    response_model=Message,
    dependencies=[Depends(usage_quota_guard)],
)
async def send_message(
    session_id: str,
    body: MessageSend,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> Message:
    await require_chat_session_owner(principal, session_id)
    if body.character_id:
        await require_playable_character(db, principal, body.character_id)
    # Rewind guard (UX-6): the whole turn — player message persisted through
    # GM reply persisted — is in flight, so POST .../rewind answers 409.
    _begin_turn(session_id)
    try:
        return await _execute_send_message(session_id, body, principal, db)
    finally:
        _end_turn(session_id)


async def _execute_send_message(
    session_id: str,
    body: MessageSend,
    principal: Principal,
    db: PostgresClient,
) -> Message:
    _ensure_sessions_loaded()
    if session_id not in _SESSIONS:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")
    # A turn after a scene plays in the next one, on a world that has moved (M-36).
    await _await_world_advance(session_id, _SESSIONS[session_id], _db_save_session)
    if session_id not in _MESSAGES:
        loaded = _db_load_messages(session_id)
        if loaded:
            _MESSAGES[session_id] = loaded
            _evict_messages_cache()

    now = _now()
    msgs = _MESSAGES.setdefault(session_id, [])

    _player_meta: dict[str, Any] = {}
    if body.character_id:
        _player_meta["character_id"] = body.character_id
    if body.chat_mode:
        _player_meta["chat_mode"] = body.chat_mode
    player_msg = make_player_message(
        session_id,
        body.content,
        timestamp=now,
        metadata=_player_meta or None,
    )
    msgs.append(player_msg)
    _db_save_message(player_msg)

    session = _SESSIONS.get(session_id, {})

    tone_result = _handle_tone_command(body.content, session_id)
    if tone_result is not None:
        narrative, meta = tone_result
        gm_msg = _make_gm_msg(session_id, narrative, meta)
        msgs.append(gm_msg)
        _db_save_message(gm_msg)
        asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
        return Message(**gm_msg)

    # === OOC / AI Persona mode (chat_mode == "ooc") ===
    if body.chat_mode == "ooc" and body.character_id:
        from .chat_loops import run_ooc_turn

        narrative, meta = await run_ooc_turn(
            session_id,
            body.content,
            body.character_id,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
        )
        gm_msg = _make_gm_msg(session_id, narrative, meta)
        msgs.append(gm_msg)
        _db_save_message(gm_msg)
        gm_msg["chat_mode"] = "ooc"
        gm_msg["character_id"] = body.character_id
        asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
        return Message(**gm_msg)

    # === IC with is_ooc_persona (skip SceneLoop, bare character context) ===
    if body.is_ooc_persona and body.character_id:
        from .chat_loops import run_ooc_turn

        narrative, meta = await run_ooc_turn(
            session_id,
            body.content,
            body.character_id,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
        )
        gm_msg = _make_gm_msg(session_id, narrative, meta)
        msgs.append(gm_msg)
        _db_save_message(gm_msg)
        gm_msg["chat_mode"] = "ooc"
        gm_msg["character_id"] = body.character_id
        asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
        return Message(**gm_msg)

    # === IC with character_id: update session speaker so SceneLoop uses it ===
    if body.character_id and body.chat_mode == "ic":
        session["speaker_character_id"] = body.character_id
        # Invalidate cached scene loop so it picks up the new actor
        _SESSIONS[session_id] = session
        _pop_scene_loop(session_id)

    if session.get("mode") == "world_architect":
        narrative, meta = await _run_world_architect_turn(
            session_id,
            body.content,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
            db_load_messages=_db_load_messages,
        )
    elif await _begin_story_intent(session, body.content):
        # Typed "begin story" (or "confirm", "looks good", …) while Session
        # Zero awaits confirmation — run the same finalize path as the button.
        return await begin_story(session_id, principal)
    elif session.get("phase") in (
        "awaiting_character",
        "character_interview",
        "char_creation",
        "session_zero",
    ):
        narrative, meta = await _run_preplay_turn(
            session_id,
            body.content,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
            db_save_message=_db_save_message,
            session_game_system_doc=_session_game_system_doc,
            gsr_available=_GSR_AVAILABLE,
        )
    elif session.get("phase") == "scene_ended":
        # Between scenes: bootstrap the next scene or let the player continue
        story_id, scene_id, _ = _bootstrap_story_scene(session)
        _db_save_session(session)
        if scene_id:
            narrative = "The world settles. A new scene opens before you — what do you do?"
            meta = {
                "type": "scene_resume",
                "phase": "active_play",
                "story_id": story_id,
                "scene_id": scene_id,
            }
        else:
            narrative, meta = await _run_scene_turn(
                session_id,
                body.content,
                sessions=_SESSIONS,
                messages=_MESSAGES,
                db_save_session=_db_save_session,
                db_load_messages=_db_load_messages,
                bootstrap_story_scene=_bootstrap_story_scene,
                session_game_system_doc=_session_game_system_doc,
                gsr_available=_GSR_AVAILABLE,
            )
    else:
        narrative, meta = await _run_scene_turn(
            session_id,
            body.content,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
            db_load_messages=_db_load_messages,
            bootstrap_story_scene=_bootstrap_story_scene,
            session_game_system_doc=_session_game_system_doc,
            gsr_available=_GSR_AVAILABLE,
        )
    gm_msg = _make_gm_msg(session_id, narrative, meta)
    msgs.append(gm_msg)
    _db_save_message(gm_msg)

    if session_id in _SESSIONS:
        if meta.get("working_state"):
            _SESSIONS[session_id]["latest_working_state"] = meta["working_state"]
        if meta.get("scene_checkpoint"):
            _SESSIONS[session_id]["latest_scene_checkpoint"] = meta["scene_checkpoint"]
        if meta.get("social_read"):
            _SESSIONS[session_id]["latest_social_read"] = meta["social_read"]
        if meta.get("relationship_snapshot"):
            _SESSIONS[session_id]["latest_relationship_snapshot"] = meta["relationship_snapshot"]
        _SESSIONS[session_id]["updated_at"] = now
        _db_save_session(_SESSIONS[session_id])

    asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
    return Message(**gm_msg)


# ---------------------------------------------------------------------------
# Rewind — Undo / Edit-last-turn / Regenerate (UX-6 item 3)
# ---------------------------------------------------------------------------

_REWIND_IN_FLIGHT_DETAIL = "A GM turn is still in flight — wait for it to finish before rewinding."
_REWIND_NO_PLAYER_DETAIL = "No player message to rewind in this session."
_REWIND_CANON_DETAIL = "The GM's last turn already changed canon; it can't be rewound."
_REWIND_CANON_UNAVAILABLE = "Couldn't verify canon changes for this turn — rewind aborted."
_REWIND_REJECT_REASON = "rewound"


async def _rewind_list_proposals(
    *,
    scene_uuid: uuid.UUID | None,
    story_uuid: uuid.UUID | None,
) -> list[Any]:
    """Proposals in the exchange's story (or scene) scope, read off-loop.

    Seam for tests. Fails closed (503): without the listing there is no way
    to prove the exchange's canon is still pending, and rewind must never
    guess over CanonKeeper.
    """
    if not _REWIND_PROPOSALS_AVAILABLE:
        raise HTTPException(status_code=503, detail=_REWIND_CANON_UNAVAILABLE)
    # Story scope is broader (it also covers story-level proposals with no
    # scene), so prefer it whenever the session has one.
    flt = (
        _RewindProposedChangeFilter(story_id=story_uuid, limit=1000)
        if story_uuid is not None
        else _RewindProposedChangeFilter(scene_id=scene_uuid, limit=1000)
    )
    try:
        resp: Any = await _rewind_run_read(_rewind_list_proposed_changes_tool, flt)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001  # reason: boundary fails closed with a readable 503
        logger.warning("rewind: proposal listing failed: %s", exc)
        raise HTTPException(status_code=503, detail=_REWIND_CANON_UNAVAILABLE) from exc
    return list(resp.proposed_changes)


async def _rewind_reject_proposal(proposal_id: uuid.UUID) -> None:
    """Reject one pending proposal with reason "rewound" (MongoDB tool only).

    Seam for tests. ``mongodb_update_proposed_change`` only allows
    pending -> rejected; a ValueError means a concurrent decision (canon
    moved) and surfaces as the 409 refusal before any transcript mutation.
    """
    if not _REWIND_PROPOSALS_AVAILABLE:
        raise HTTPException(status_code=503, detail=_REWIND_CANON_UNAVAILABLE)
    await _rewind_run_read(
        mongodb_update_proposed_change,
        proposal_id,
        ProposedChangeUpdate(
            status=ProposalStatus.REJECTED,
            decision_metadata=DecisionMetadata(
                decided_by="rewind",
                decided_at=datetime.now(UTC),
                reason=_REWIND_REJECT_REASON,
            ),
        ),
    )


def _proposal_belonged_to_exchange(
    proposal: Any,
    *,
    turn_ids: set[str],
    since: datetime | None,
) -> bool:
    """True when a proposal was created by the exchange being rewound.

    Primary key is the turn linkage the scene loop stamps on both the GM
    message metadata and the persisted proposal. Proposals without one
    (preplay / legacy docs) fall back to the exchange's time window: created
    at-or-after the rewound player message.
    """
    turn_id = getattr(proposal, "turn_id", None)
    if turn_id is not None:
        return str(turn_id) in turn_ids
    if since is None:
        return False
    created_at = getattr(proposal, "created_at", None)
    if not isinstance(created_at, datetime):
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at >= since


async def _rewind_exchange_proposals(
    session: dict[str, Any],
    removed: list[dict[str, Any]],
) -> None:
    """Canon gate for the rewound exchange.

    Accepted/committed proposals from the exchange make it un-rewindable
    (409 before anything is mutated). Still-pending ones are rejected with
    reason "rewound" through the data-layer tool — this route never touches
    Neo4j itself (CanonKeeper owns the graph).
    """
    turn_ids: set[str] = set()
    scene_id: Any = session.get("scene_id")
    story_id: Any = session.get("story_id")
    for msg in removed:
        meta = msg.get("metadata") or {}
        if meta.get("turn_id"):
            turn_ids.add(str(meta["turn_id"]))
        if meta.get("scene_id"):
            scene_id = meta["scene_id"]
        if meta.get("story_id"):
            story_id = meta["story_id"]

    since: datetime | None = None
    raw_ts = removed[0].get("timestamp") if removed else None
    if isinstance(raw_ts, str):
        try:
            parsed = datetime.fromisoformat(raw_ts)
            since = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError:
            since = None

    scene_uuid = as_uuid(str(scene_id) if scene_id else None)
    story_uuid = as_uuid(str(story_id) if story_id else None)
    if scene_uuid is None and story_uuid is None:
        # Not scopeable (unit tests / pre-universe sessions): nothing can
        # have been proposed against it, so there is no canon to gate.
        return

    proposals = await _rewind_list_proposals(scene_uuid=scene_uuid, story_uuid=story_uuid)
    matched = [
        proposal for proposal in proposals if _proposal_belonged_to_exchange(proposal, turn_ids=turn_ids, since=since)
    ]
    if any(getattr(p, "status", None) == ProposalStatus.ACCEPTED for p in matched):
        raise HTTPException(status_code=409, detail=_REWIND_CANON_DETAIL)
    for proposal in matched:
        if getattr(proposal, "status", None) != ProposalStatus.PENDING:
            continue
        try:
            await _rewind_reject_proposal(proposal.proposal_id)
        except ValueError as exc:
            logger.warning("rewind: could not reject proposal %s: %s", proposal.proposal_id, exc)
            raise HTTPException(status_code=409, detail=_REWIND_CANON_DETAIL) from exc


_REWIND_SCENE_CHECKPOINT_UNAVAILABLE = "Couldn't roll back the scene checkpoint — rewind aborted."


async def _rewind_scene_checkpoint(
    session: dict[str, Any],
    removed: list[dict[str, Any]],
) -> None:
    """Roll the scene's MongoDB LangGraph checkpoint back before the rewound turn.

    Seam for tests. Runs only when the excised exchange contains a scene
    turn (``metadata.type == "scene_turn"``), through ``SceneLoop.backtrack``
    — the agents-layer API that restores the checkpoint from before the
    last player turn and undoes that turn's scene writes (P-7). The router
    never touches the store itself.

    Refuses with 409 when the turn's writes can't be undone (its canon was
    committed) and fails closed with 503 on storage errors — both BEFORE
    any transcript mutation, so a refusal leaves the exchange intact.
    """
    turn_meta = next(
        (meta for meta in (m.get("metadata") or {} for m in removed) if meta.get("type") == "scene_turn"),
        None,
    )
    if turn_meta is None:
        return

    def _scope(value: Any) -> uuid.UUID | None:
        return as_uuid(str(value)) if value else None

    scene_uuid = _scope(turn_meta.get("scene_id")) or _scope(session.get("scene_id"))
    story_uuid = _scope(turn_meta.get("story_id")) or _scope(session.get("story_id"))
    if scene_uuid is None or story_uuid is None:
        logger.warning("rewind: scene turn without scene/story scope; checkpoint rollback skipped")
        return

    try:
        from monitor_agents.loops.scene_loop import SceneLoop
    except Exception as exc:  # noqa: BLE001  # reason: optional dependency import: fail closed when agents are missing
        logger.warning("rewind: SceneLoop unavailable for checkpoint rollback: %s", exc)
        raise HTTPException(status_code=503, detail=_REWIND_SCENE_CHECKPOINT_UNAVAILABLE) from exc

    raw_universe = session.get("universe_id") or session.get("world_id")
    loop = SceneLoop(
        scene_id=scene_uuid,
        story_id=story_uuid,
        universe_id=as_uuid(str(raw_universe)) if raw_universe else None,
        owner_id=session.get("owner_id"),
    )
    try:
        result = await loop.backtrack()
    except Exception as exc:  # noqa: BLE001  # reason: fail closed — a failed rollback must not be reported as success
        logger.warning("rewind: scene checkpoint rollback failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=503, detail=_REWIND_SCENE_CHECKPOINT_UNAVAILABLE) from exc

    if not isinstance(result, dict) or not result.get("error"):
        return
    error = str(result["error"])
    if "Cannot backtrack further" in error:
        # No checkpoint thread (or no completed turn on it): nothing to roll back.
        logger.info("rewind: no scene checkpoint to roll back for scene %s", scene_uuid)
        return
    if "accepted into canon" in error:
        raise HTTPException(status_code=409, detail=error)
    logger.warning("rewind: scene checkpoint rollback refused: %s", error)
    raise HTTPException(status_code=503, detail=_REWIND_SCENE_CHECKPOINT_UNAVAILABLE)


async def _rewind_conversation_loop(
    session_id: str,
    removed: list[dict[str, Any]],
) -> None:
    """Trim an active NPC ConversationLoop back to before the rewound exchange.

    Seam for tests. Only exchanges the conversation loop produced
    (``metadata.type == "conversation_turn"``) are trimmed — anything else
    leaves the cached loop untouched. A failure is logged and the loop kept:
    popping it instead would end the conversation outright.
    """
    if not any((m.get("metadata") or {}).get("type") == "conversation_turn" for m in removed):
        return
    loop = _get_conversation_loop(session_id)
    if loop is None:
        return
    try:
        removed_turns = await loop.trim_last_exchange()
    except Exception as exc:  # noqa: BLE001  # reason: the transcript is already excised; a trim failure degrades, never aborts
        logger.warning("rewind: conversation loop trim failed: %s", exc, exc_info=True)
        return
    logger.info("rewind: conversation loop trimmed %s turn entries", removed_turns)


def _rewind_session_state(
    session: dict[str, Any],
    removed: list[dict[str, Any]],
    remaining: list[dict[str, Any]],
) -> None:
    """Drop the session fields the rewound exchange produced; re-derive the rest.

    ``pending_consequence`` / ``pending_dice_request`` belong to the excised
    turn when they carry its ``turn_id`` (or the removed GM metadata asked
    for them). The ``latest_*`` working state falls back to the new last GM
    message's metadata, mirroring ``build_session_state_payload``.
    """
    removed_metas = [(m.get("metadata") or {}) for m in removed]
    removed_turn_ids = {str(meta["turn_id"]) for meta in removed_metas if meta.get("turn_id")}

    pending_consequence = session.get("pending_consequence") or {}
    if pending_consequence.get("turn_id") in removed_turn_ids or any(
        meta.get("requires_player_choice") for meta in removed_metas
    ):
        session.pop("pending_consequence", None)

    pending_dice = session.get("pending_dice_request") or {}
    if pending_dice.get("turn_id") in removed_turn_ids or any(meta.get("dice_request") for meta in removed_metas):
        session.pop("pending_dice_request", None)

    last_gm = next((m for m in reversed(remaining) if m.get("role") in ("gm", "character")), None)
    last_meta = (last_gm.get("metadata") or {}) if last_gm else {}
    for session_key, meta_key in (
        ("latest_working_state", "working_state"),
        ("latest_scene_checkpoint", "scene_checkpoint"),
        ("latest_social_read", "social_read"),
        ("latest_relationship_snapshot", "relationship_snapshot"),
    ):
        value = last_meta.get(meta_key)
        if value:
            session[session_key] = value
        else:
            session.pop(session_key, None)
    session["updated_at"] = _now()


@router.post("/{session_id}/rewind", response_model=RewindResponse)
async def rewind_last_exchange(
    session_id: str,
    principal: Principal = Depends(get_current_user),
) -> RewindResponse:
    """Remove the last exchange: the final player message plus every message after it.

    Powers the play UI's Undo / Edit-last-turn / Regenerate controls (UX-6):
    the exchange is excised from the in-process cache and the persisted
    store, its still-pending proposals are rejected with reason "rewound",
    the scene's MongoDB checkpoint is rolled back to before the exchange's
    scene turn (``SceneLoop.backtrack`` — with that turn's scene writes),
    an active NPC ConversationLoop has the exchange trimmed from its memory
    (``ConversationLoop.trim_last_exchange`` — the conversation stays open),
    session/loop state keyed to it is cleared, and the remaining transcript
    stays untouched everywhere else. Refuses with 409 while a turn — or an
    end-scene / wrap-up operation — is in flight (never excise a
    half-written exchange), with 409 when the exchange's canon is already
    accepted/committed, and with 409/503 when the checkpoint can't be
    rolled back; proposals move only through the data-layer tools, never a
    direct Neo4j write.
    """
    await require_chat_session_owner(principal, session_id)
    if turn_in_flight(session_id):
        raise HTTPException(status_code=409, detail=_REWIND_IN_FLIGHT_DETAIL)

    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session_id not in _MESSAGES:
        loaded = _db_load_messages(session_id)
        if loaded:
            _MESSAGES[session_id] = loaded
            _evict_messages_cache()

    msgs = _MESSAGES.get(session_id, [])
    player_idx = max((i for i, m in enumerate(msgs) if m.get("role") == "player"), default=-1)
    if player_idx < 0:
        raise HTTPException(status_code=404, detail=_REWIND_NO_PLAYER_DETAIL)

    removed_msgs = msgs[player_idx:]
    last_player_text = str(removed_msgs[0].get("content") or "")

    # Canon gate BEFORE any mutation (raises 409 / 503 without touching state).
    await _rewind_exchange_proposals(session, removed_msgs)

    # Scene checkpoint rollback runs under the same fail-closed rule: it can
    # still refuse (canon committed / storage down) while the transcript is
    # untouched, so a 409/503 here costs nothing.
    await _rewind_scene_checkpoint(session, removed_msgs)

    # 1. In-process transcript.
    remaining = msgs[:player_idx]
    _MESSAGES[session_id] = remaining

    # 2. Persisted store (+ shared Redis cache) — monkeypatched by tests.
    _db_delete_messages(session_id, [str(m["id"]) for m in removed_msgs if m.get("id")])

    # 3. Session fields keyed to the exchange.
    _rewind_session_state(session, removed_msgs, remaining)
    _db_save_session(session)

    # 4. Cached turn loops: preplay/scene caches rebuild without the rewound
    #    exchange, while an active NPC ConversationLoop keeps running and has
    #    the exchange trimmed out of its memory in place.
    _pop_scene_loop(session_id)
    _pop_session_zero_loop(session_id)
    _pop_char_creation_loop(session_id)
    await _rewind_conversation_loop(session_id, removed_msgs)

    asyncio.create_task(fanout_event(session_id, {"type": "rewound", "removed": len(removed_msgs)}))
    return RewindResponse(removed=len(removed_msgs), last_player_text=last_player_text)


async def end_session_runtime(session_id: str) -> None:
    """Stop a session that is going away: its loops, cached state and listeners."""
    _ensure_sessions_loaded()
    _SESSIONS.pop(session_id, None)
    _MESSAGES.pop(session_id, None)
    _pop_scene_loop(session_id)
    _pop_char_creation_loop(session_id)
    _pop_session_zero_loop(session_id)
    _pop_conversation_loop(session_id)

    listeners = list(_WS_SUBSCRIBERS.pop(session_id, set()))
    task = _WS_FANOUT_TASKS.pop(session_id, None)
    if task is not None and not task.done():
        task.cancel()
    for listener in listeners:
        with contextlib.suppress(Exception):  # intentional: best-effort listener close during WS teardown
            await listener.close(code=1000)

    purge_chat_runtime_cache(session_id)


@router.delete("/{session_id}", status_code=204)
async def delete_session(session_id: str, principal: Principal = Depends(get_current_user)) -> None:
    await require_chat_session_owner(principal, session_id)
    await end_session_runtime(session_id)
    try:
        from monitor_data.db.mongodb import get_mongodb_client

        mdb = get_mongodb_client()
        mdb.get_collection("chat_sessions").delete_one({"id": session_id})
        mdb.get_collection("chat_messages").delete_many({"session_id": session_id})
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in delete_session)
        logger.debug("delete_session DB cleanup failed: %s", exc)


@router.patch("/{session_id}", response_model=Session)
async def update_session(
    session_id: str,
    body: SessionPatch | None = None,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> Session:
    await require_chat_session_owner(principal, session_id)
    if body is not None:
        if body.speaker_character_id:
            # Same ownership check as the other controlled-character paths
            # (session create / IC send): foreign → generic 404.
            await require_playable_character(db, principal, body.speaker_character_id)
        if body.scene_id:
            await require_scene_owner(db, principal, body.scene_id)
        if body.story_id:
            await require_story_owner(db, principal, body.story_id)
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")
    if body is not None and body.title is not None:
        title = body.title.strip()
        if title:
            session["title"] = title[:200]
    if body is not None and body.tone is not None:
        if body.tone not in _VALID_TONES:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail=f"Invalid tone. Must be one of: {', '.join(sorted(_VALID_TONES))}",
            )
        session["tone"] = body.tone
    scene_id = body.scene_id if body is not None else None
    story_id = body.story_id if body is not None else None
    if body is not None and body.gm_profile_id is not None:
        session["gm_profile_id"] = body.gm_profile_id
        session["tone"] = session.get("tone", "dramatic")
    if scene_id is not None:
        session["scene_id"] = scene_id
    if story_id is not None:
        session["story_id"] = story_id
    if body is not None and body.chat_mode is not None:
        if body.chat_mode not in ("ic", "ooc"):
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail="Invalid chat_mode. Must be one of: ic, ooc",
            )
        session["chat_mode"] = body.chat_mode
    if body is not None and body.roll_model is not None:
        if body.roll_model not in ("tap", "manual", "gm"):
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail="Invalid roll_model. Must be one of: tap, manual, gm",
            )
        session["roll_model"] = body.roll_model
    if body is not None and body.archived is not None:
        session["archived"] = body.archived
    if body is not None and body.speaker_character_id:
        session["speaker_character_id"] = body.speaker_character_id
        # The switch takes effect immediately: rebuild the cached SceneLoop
        # on the next turn so it runs as the new actor (same seam as the IC
        # send path).
        _SESSIONS[session_id] = session
        _pop_scene_loop(session_id)
    session["updated_at"] = _now()
    _db_save_session(session)
    return Session(**session, message_count=len(_MESSAGES.get(session_id, [])))


# ---------------------------------------------------------------------------
# Scene lifecycle — explicit scene-end endpoint (Phase 0.4)
# ---------------------------------------------------------------------------


@router.get("/{session_id}/world")
async def get_world_status(session_id: str, principal: Principal = Depends(get_current_user)) -> dict[str, Any]:
    """Whether the world is still moving after the last scene (M-36).

    ``status`` is ``advancing``, ``ready`` or ``failed``; the next turn waits
    while it is ``advancing``.
    """
    await require_chat_session_owner(principal, session_id)
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")
    return _world_status(session_id, session)


@router.post(
    "/{session_id}/end-scene",
    response_model=Message,
    dependencies=[Depends(usage_quota_guard)],
)
async def end_scene(session_id: str, principal: Principal = Depends(get_current_user)) -> Message:
    await require_chat_session_owner(principal, session_id)
    """
    Force scene completion: canonize pending proposals, advance the story,
    and prepare the next scene for play.

    This is the REST equivalent of sending ``/end-scene`` via chat.
    """
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="Session not found")

    scene_id = session.get("scene_id")
    story_id = session.get("story_id")
    if not scene_id or not story_id:
        from fastapi import HTTPException

        raise HTTPException(
            status_code=400,
            detail="No active scene to end. Start a scene first.",
        )

    # Rewind guard (UX-6): from here the transcript and session phase are
    # being rewritten, so POST .../rewind answers 409 until this finishes.
    _begin_turn(session_id)
    try:
        await _await_world_advance(session_id, session, _db_save_session)
        narrative, meta = await _run_end_scene(
            session_id,
            session,
            sessions=_SESSIONS,
            messages=_MESSAGES,
            db_save_session=_db_save_session,
            db_load_messages=_db_load_messages,
            bootstrap_story_scene=_bootstrap_story_scene,
            # The recap now; the world moves after, shown by GET .../world (M-36).
            background=True,
        )

        now = _now()
        gm_msg = _make_gm_msg(session_id, narrative, meta)
        msgs = _MESSAGES.setdefault(session_id, [])
        msgs.append(gm_msg)
        _db_save_message(gm_msg)

        # Persist updated session state
        if session_id in _SESSIONS:
            if meta.get("working_state"):
                _SESSIONS[session_id]["latest_working_state"] = meta["working_state"]
            if meta.get("scene_checkpoint"):
                _SESSIONS[session_id]["latest_scene_checkpoint"] = meta["scene_checkpoint"]
            if meta.get("social_read"):
                _SESSIONS[session_id]["latest_social_read"] = meta["social_read"]
            if meta.get("relationship_snapshot"):
                _SESSIONS[session_id]["latest_relationship_snapshot"] = meta["relationship_snapshot"]
            _SESSIONS[session_id]["updated_at"] = now
            _db_save_session(_SESSIONS[session_id])

        asyncio.create_task(fanout_completed_gm_message(session_id, gm_msg))
        return Message(**gm_msg)
    finally:
        _end_turn(session_id)


# ---------------------------------------------------------------------------
# Skip-preplay — [G-1](c) affordance to jump from Session Zero / character
# creation straight into active_play.
# ---------------------------------------------------------------------------


_PREPLAY_PHASES = frozenset({"awaiting_character", "character_interview", "session_zero", "char_creation"})
_CHARACTER_SETUP_PHASES = frozenset({"awaiting_character", "character_interview", "char_creation"})


@router.post(
    "/{session_id}/skip-preplay",
    response_model=Message,
    dependencies=[Depends(usage_quota_guard)],
)
async def skip_preplay(session_id: str, principal: Principal = Depends(get_current_user)) -> Message:
    await require_chat_session_owner(principal, session_id)
    """Use safe defaults for Session Zero and invoke the normal Begin path.

    Character selection/creation remains an invariant: a player cannot skip
    into narration without a bound character. Once a character exists, this
    endpoint persists explicit default agreements and uses the same idempotent
    finalizer as the Begin Story action.
    """
    _ensure_sessions_loaded()
    session = _SESSIONS.get(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    current_phase = session.get("phase", "")
    if current_phase not in _PREPLAY_PHASES:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot skip-preplay from phase '{current_phase}'",
        )
    if current_phase in _CHARACTER_SETUP_PHASES and not session.get("character_id"):
        raise HTTPException(
            status_code=409,
            detail="Select or create a player character before beginning the story",
        )

    system_doc = _session_game_system_doc(session)
    if current_phase != "session_zero":
        await start_story_agreements(
            session_id,
            session,
            system_doc=system_doc,
        )

    from monitor_agents.story_agreements import StoryAgreements

    existing = session.get("story_agreements")
    if isinstance(existing, dict):
        agreements = StoryAgreements.model_validate(existing).model_copy(
            update={"source": "skipped", "confirmed": False, "confirmed_at": None}
        )
    else:
        agreements = StoryAgreements(
            story_premise=str(session.get("story_premise") or "").strip(),
            tone=session.get("tone", "dramatic"),
            source="skipped",
        )
    session["story_agreements"] = agreements.model_dump(mode="json")
    session["phase"] = "session_zero"
    session["updated_at"] = _now()
    _db_save_session(session)

    _pop_session_zero_loop(session_id)
    _pop_char_creation_loop(session_id)
    return await begin_story(session_id, principal)


# ---------------------------------------------------------------------------
# WebSocket — streaming GM responses
# ---------------------------------------------------------------------------


async def _ws_turn_frames(websocket: WebSocket, session_id: str) -> AsyncGenerator[str, None]:
    """Yield inbound frames while marking the session turn-in-flight per frame.

    The mark starts when a frame arrives (the whole frame's processing is the
    turn) and clears in this generator's ``finally`` — which runs when the
    consumer asks for the next frame, when the consumer's loop exits, or when
    ``chat_websocket`` closes the generator in its own ``finally``. Combined
    with the idempotent per-socket ``_end_ws_frame`` pop, every exit path
    (success, error, ``break``, disconnect) clears exactly one mark.
    """
    while True:
        raw = await websocket.receive_text()
        _begin_ws_frame(websocket, session_id)
        try:
            yield raw
        finally:
            _end_ws_frame(websocket)


@ws_router.websocket("/ws/{session_id}", dependencies=[Depends(get_current_ws_principal)])
async def chat_websocket(websocket: WebSocket, session_id: str) -> None:
    # Authenticate and authorize BEFORE accept(): no frame is read, no
    # subscriber registered, nothing persisted until both pass.
    # 4401 = unauthenticated/invalid credentials, 4404 = foreign/missing session.
    # The route-level get_current_ws_principal dependency is the framework
    # guard: it rejects an anonymous handshake before the handler runs, so the
    # route can never be reached without a credential. The handler resolves
    # the principal itself as well, because it revalidates every inbound
    # frame below.
    settings = get_settings()
    db = get_postgres_client()
    try:
        await db.connect()
        principal = await resolve_principal(
            authorization=websocket.headers.get("authorization"),
            cookies=dict(websocket.cookies),
            settings=settings,
            db=db,
        )
        await require_chat_session_owner(principal, session_id)
    except HTTPException as exc:
        await websocket.close(code=4401 if exc.status_code == 401 else 4404)
        return
    except Exception:  # noqa: BLE001  # reason: WS boundary fails closed on any unexpected error
        logger.warning("websocket auth failed", exc_info=True)
        await websocket.close(code=4401)
        return

    await websocket.accept()
    ws_register(session_id, websocket)
    _ensure_sessions_loaded()
    if session_id not in _MESSAGES:
        loaded = _db_load_messages(session_id)
        if loaded:
            _MESSAGES[session_id] = loaded
            _evict_messages_cache()

    frames = _ws_turn_frames(websocket, session_id)
    try:
        async for raw in frames:
            try:
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("WebSocket frame must be a JSON object.")
            except (ValueError, TypeError) as exc:
                if not await _send_ws_payload(websocket, {"type": "error", "detail": f"Invalid JSON payload: {exc}"}):
                    break
                continue
            msg_type: str = str(data.get("type", "message") or "message")
            raw_content = data.get("content", "")
            content = raw_content if isinstance(raw_content, str) else ""

            # Heartbeats are transport control frames, not player turns.  The
            # browser sends one every 30 seconds; letting it fall through would
            # persist an empty player message and invoke the GM indefinitely.
            if msg_type == "ping":
                if not await _send_ws_payload(websocket, {"type": "pong"}):
                    break
                continue

            # Revalidate auth on every inbound turn-producing frame: expired or
            # revoked sessions and banned users are cut off mid-connection.
            try:
                principal = await resolve_principal(
                    authorization=websocket.headers.get("authorization"),
                    cookies=dict(websocket.cookies),
                    settings=settings,
                    db=db,
                )
                await require_chat_session_owner(principal, session_id)
            except HTTPException:
                await _send_ws_payload(websocket, {"type": "error", "detail": "Not authenticated"})
                await websocket.close(code=4401)
                break

            # Reject blank normal turns at the protocol boundary so malformed
            # clients cannot trigger narration without player input.
            if msg_type == "message" and not content.strip():
                if not await _send_ws_payload(
                    websocket,
                    {"type": "error", "detail": "Message content cannot be empty."},
                ):
                    break
                continue

            now = _now()
            msgs = _MESSAGES.setdefault(session_id, [])

            # Handle dice_result
            if msg_type == "dice_result":
                spec: str = str(data.get("spec") or "")
                try:
                    value: int = int(data.get("value", 0))
                except (TypeError, ValueError):
                    if not await _send_ws_payload(
                        websocket,
                        {"type": "error", "detail": "dice_result value must be an integer."},
                    ):
                        break
                    continue
                # reason: `list` is the bare generic missing type parameters; `data` is `Any` (json.loads return), so `.get("rolls", [])` is `Any` and cannot be parameterized without narrowing
                rolls: list = data.get("rolls", [])  # type: ignore
                reason: str = data.get("reason", spec)

                rolls_str = f"[{', '.join(str(r) for r in rolls)}]" if rolls else ""
                content = (
                    f"[DICE RESULT] {reason}: rolled {spec}{' ' + rolls_str if rolls_str else ''} = {value}. "
                    "Continue the narrative taking this result into account."
                )
                player_display = (
                    f"🎲 **{reason}** — rolled *{spec}*: {rolls_str} = **{value}**"
                    if rolls_str
                    else f"🎲 **{reason}** — *{spec}* = **{value}** *(manual)*"
                )
                player_msg = make_player_message(
                    session_id,
                    player_display,
                    timestamp=now,
                    metadata={
                        "type": "dice_result",
                        "spec": spec,
                        "value": value,
                        "rolls": rolls,
                        "reason": reason,
                    },
                )
                msgs.append(player_msg)
                _db_save_message(player_msg)
            elif msg_type == "roll_request":
                # Server-authoritative tap-to-roll: the player asked for a roll
                # but the SERVER generates the dice (see _server_roll_from_pending).
                spec = data.get("spec", "1d20")
                reason = data.get("reason", spec)
                content = (
                    f"[ROLL REQUEST] {reason}: roll {spec}. "
                    "Roll on the server and continue the narrative with the result."
                )
                player_display = f"🎲 **{reason}** — rolling *{spec}*…"
                player_msg = make_player_message(
                    session_id,
                    player_display,
                    timestamp=now,
                    metadata={"type": "roll_request", "spec": spec, "reason": reason},
                )
                msgs.append(player_msg)
                _db_save_message(player_msg)
            else:
                player_msg = make_player_message(session_id, content, timestamp=now)
                msgs.append(player_msg)
                _db_save_message(player_msg)

            gm_id = str(uuid.uuid4())

            # Inline /tone command
            tone_result = _handle_tone_command(content, session_id)
            if tone_result is not None:
                _narrative, _meta = tone_result
                gm_msg = _make_gm_msg(session_id, _narrative, _meta)
                gm_msg["id"] = gm_id
                msgs.append(gm_msg)
                _db_save_message(gm_msg)

                start_payload = {"type": "start", "message_id": gm_id}
                # Tone changes have no thinking phase — emit composing + done
                # directly so the UI flow stays consistent.
                composing_payload = {"type": "composing", "message_id": gm_id}
                token_payload = {
                    "type": "token",
                    "message_id": gm_id,
                    "token": _narrative,
                }
                done_payload = {"type": "done", "message_id": gm_id, "metadata": _meta}

                if not await _send_ws_payload(websocket, start_payload):
                    break
                await fanout_event(session_id, start_payload, exclude=websocket)
                if not await _send_ws_payload(websocket, composing_payload):
                    break
                await fanout_event(session_id, composing_payload, exclude=websocket)
                if not await _send_ws_payload(websocket, token_payload):
                    break
                await fanout_event(session_id, token_payload, exclude=websocket)
                if not await _send_ws_payload(websocket, done_payload):
                    break
                await fanout_event(session_id, done_payload, exclude=websocket)
                continue

            # Typed "begin story" while Session Zero awaits confirmation —
            # same finalize path as the Begin Story button. begin_story
            # persists the opening and streams it to every subscriber
            # (this socket included) via fanout_completed_gm_message.
            if await _begin_story_intent(_SESSIONS.get(session_id, {}), content):
                try:
                    await begin_story(session_id, principal)
                    continue
                except HTTPException:
                    pass  # fall through to the normal pre-play turn

            start_payload = {"type": "start", "message_id": gm_id}
            composing_payload = {"type": "composing", "message_id": gm_id}
            if not await _send_ws_payload(websocket, start_payload):
                break
            await fanout_event(session_id, start_payload, exclude=websocket)
            if not await _send_ws_payload(websocket, composing_payload):
                break
            await fanout_event(session_id, composing_payload, exclude=websocket)

            streamed_tokens = False
            delivered = True

            # reason: `data` parameter intentionally untyped and return intentionally absent — stream runtime emits heterogeneous payload shapes (str/dict/None) and this callback dispatches on kind
            async def on_event(kind: str, data):  # type: ignore
                """Dispatch a stream callback from dspy_runtime.

                The runtime emits three kinds:
                  - "thinking_chunk": pre-narrative CoT text
                  - "thinking_end": transition to narrative prose
                  - "narrative_token": a piece of narrative prose

                Each is forwarded as a typed WS payload so the client can render
                thinking bubbles, typing indicators, and streaming prose
                distinctly. We tolerate the legacy single-arg shape so callers
                that haven't been updated don't crash.
                """
                nonlocal streamed_tokens, delivered
                if not delivered:
                    return
                if kind == "narrative_token" and isinstance(data, str):
                    streamed_tokens = True
                    payload = {"type": "token", "message_id": gm_id, "token": data}
                elif kind == "thinking_chunk" and isinstance(data, str):
                    payload = {"type": "thinking", "message_id": gm_id, "delta": data}
                elif kind == "thinking_end":
                    payload = {"type": "thinking_end", "message_id": gm_id}
                elif kind == "tool_call" and isinstance(data, dict):
                    # Phase 2B: an MCP tool is being invoked. Forward to the
                    # client so it can render an inline tool card while the
                    # tool runs. The client correlates the matching
                    # tool_result via the shared `id`.
                    payload = {
                        "type": "tool_call",
                        "message_id": gm_id,
                        # reason: `data` is `Any` (no annotation on on_event); `.get()` returns `Any | None` which the dict literal cannot narrow to str
                        "id": data.get("id"),  # type: ignore
                        # reason: same as above — `Any | None` cannot narrow to str
                        "name": data.get("name"),  # type: ignore
                        # reason: same as above — `Any | dict[Any, Any]` cannot narrow to dict[str, Any] for the literal value
                        "args": data.get("args") or {},  # type: ignore
                    }
                elif kind == "tool_result" and isinstance(data, dict):
                    payload = {
                        "type": "tool_result",
                        "message_id": gm_id,
                        # reason: `data` is `Any` (no annotation on on_event); `.get()` returns `Any | None` which the dict literal cannot narrow to str
                        "tool_call_id": data.get("tool_call_id"),  # type: ignore
                        # reason: same as above — `Any | None` cannot narrow to str
                        "name": data.get("name"),  # type: ignore
                        # reason: same as above — `Any | None` cannot narrow to str
                        "result_preview": data.get("result_preview"),  # type: ignore
                        # reason: same as above — `Any | None` cannot narrow to str
                        "error": data.get("error"),  # type: ignore
                    }
                else:
                    # Unknown kind or legacy single-arg call: treat as narrative token.
                    if isinstance(data, str):
                        streamed_tokens = True
                        payload = {"type": "token", "message_id": gm_id, "token": data}
                    else:
                        return
                if not await _send_ws_payload(websocket, payload):
                    delivered = False
                else:
                    await fanout_event(session_id, payload, exclude=websocket)

            # reason: `stream_callback_var` is `ContextVar[None]` (no type parameter at the var site), so `.set()` is typed as accepting only None; passing the `on_event` callback to register it for this turn violates that
            token_cv = stream_callback_var.set(on_event)  # type: ignore
            try:
                session = _SESSIONS.get(session_id, {})
                # The next scene opens on a world that has moved (M-36).
                await _await_world_advance(session_id, session, _db_save_session)
                if session.get("mode") == "world_architect":
                    narrative, meta = await _run_world_architect_turn(
                        session_id,
                        content,
                        sessions=_SESSIONS,
                        messages=_MESSAGES,
                        db_save_session=_db_save_session,
                        db_load_messages=_db_load_messages,
                    )
                elif session.get("phase") in (
                    "awaiting_character",
                    "character_interview",
                    "char_creation",
                    "session_zero",
                ):
                    narrative, meta = await _run_preplay_turn(
                        session_id,
                        content,
                        sessions=_SESSIONS,
                        messages=_MESSAGES,
                        db_save_session=_db_save_session,
                        db_save_message=_db_save_message,
                        session_game_system_doc=_session_game_system_doc,
                        gsr_available=_GSR_AVAILABLE,
                    )
                elif session.get("phase") == "scene_ended":
                    story_id, scene_id, _ = _bootstrap_story_scene(session)
                    _db_save_session(session)
                    if scene_id:
                        narrative = "The world settles. A new scene opens before you — what do you do?"
                        meta = {
                            "type": "scene_resume",
                            "phase": "active_play",
                            "story_id": story_id,
                            "scene_id": scene_id,
                        }
                    else:
                        narrative, meta = await _run_scene_turn(
                            session_id,
                            content,
                            sessions=_SESSIONS,
                            messages=_MESSAGES,
                            db_save_session=_db_save_session,
                            db_load_messages=_db_load_messages,
                            bootstrap_story_scene=_bootstrap_story_scene,
                            session_game_system_doc=_session_game_system_doc,
                            gsr_available=_GSR_AVAILABLE,
                        )
                else:
                    narrative, meta = await _run_scene_turn(
                        session_id,
                        content,
                        sessions=_SESSIONS,
                        messages=_MESSAGES,
                        db_save_session=_db_save_session,
                        db_load_messages=_db_load_messages,
                        bootstrap_story_scene=_bootstrap_story_scene,
                        session_game_system_doc=_session_game_system_doc,
                        gsr_available=_GSR_AVAILABLE,
                    )
            except QuotaExceededError as exc:
                # The acting owner is over their daily model budget: surface a
                # readable error event instead of dropping the connection.
                quota_payload: dict[str, Any] = {
                    "type": "error",
                    "message_id": gm_id,
                    "detail": exc.user_message,
                    "error_class": "quota_exceeded",
                }
                if not await _send_ws_payload(websocket, quota_payload):
                    break
                await fanout_event(session_id, quota_payload, exclude=websocket)
                continue
            finally:
                stream_callback_var.reset(token_cv)

            if not delivered:
                break

            if meta.get("type") == "llm_provider_error":
                # A provider-level failure (rate limit, quota, auth) with no
                # narration to show. Surface it through the same "error"
                # frame + sendFailure card the frontend already renders for
                # client-side timeouts, instead of streaming a fake GM
                # message — the player should see "the AI hit a limit,
                # retry", not a blank or placeholder turn.
                error_payload: dict[str, Any] = {
                    "type": "error",
                    "message_id": gm_id,
                    "detail": narrative,
                    "error_class": meta.get("error_class"),
                }
                if meta.get("dice_request"):
                    error_payload["dice_request"] = meta["dice_request"]
                if not await _send_ws_payload(websocket, error_payload):
                    break
                await fanout_event(session_id, error_payload, exclude=websocket)
                continue

            if not streamed_tokens:
                for word in narrative.split():
                    token_payload = {
                        "type": "token",
                        "message_id": gm_id,
                        "token": word + " ",
                    }
                    if not await _send_ws_payload(websocket, token_payload):
                        delivered = False
                        break
                    await fanout_event(session_id, token_payload, exclude=websocket)
                    await asyncio.sleep(_WS_TOKEN_DELAY_SECONDS)

            if not delivered:
                break

            gm_msg = _make_gm_msg(session_id, narrative, meta)
            gm_msg["id"] = gm_id
            msgs.append(gm_msg)
            _db_save_message(gm_msg)

            if session_id in _SESSIONS:
                if meta.get("working_state"):
                    _SESSIONS[session_id]["latest_working_state"] = meta["working_state"]
                if meta.get("scene_checkpoint"):
                    _SESSIONS[session_id]["latest_scene_checkpoint"] = meta["scene_checkpoint"]
                if meta.get("social_read"):
                    _SESSIONS[session_id]["latest_social_read"] = meta["social_read"]
                if meta.get("relationship_snapshot"):
                    _SESSIONS[session_id]["latest_relationship_snapshot"] = meta["relationship_snapshot"]
                _SESSIONS[session_id]["updated_at"] = _now()
                _db_save_session(_SESSIONS[session_id])

            done_payload = {"type": "done", "message_id": gm_id, "metadata": meta}
            if not await _send_ws_payload(websocket, done_payload):
                break
            await fanout_event(session_id, done_payload, exclude=websocket)

    except WebSocketDisconnect:
        pass
    finally:
        with contextlib.suppress(Exception):  # intentional: generator cleanup must not mask teardown
            await frames.aclose()
        _end_ws_frame(websocket)
        ws_unregister(session_id, websocket)
