"""
Scene Loop — LangGraph StateGraph implementation.

LAYER: 2 (agents)
IMPORTS FROM: monitor_data (Layer 1), langgraph, external libs
CALLED BY: story_loop.py (via SceneLoop.run())

Maps the architecture doc Scene Loop (S1→S6) to a LangGraph StateGraph:

  load_context → await_user → resolve → persist_narrative → canonize_or_continue

Checkpointing via MongoDBSaver means loop state survives process restarts,
enabling resumable sessions (critical for long RP sessions).

Invariants (from CONVERSATIONAL_LOOPS.md):
- Turns NEVER write to Neo4j directly
- Scene is the atomic canonization unit
- All Neo4j writes go through CanonKeeper at scene end / checkpoint
"""

from __future__ import annotations

import os
import structlog

import anyio
import contextlib
import functools
import logging
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, StateGraph
from monitor_data.config import settings
from pydantic import BaseModel, Field

from monitor_agents.agent_factory import get_agent_factory
from monitor_agents.cast import Cast

# Pure helpers extracted into a separate module for testability
from monitor_agents.image_suggestions import (
    ImageSuggestion,
    compute_image_suggestions,
    derive_turn_signals,
    resolution_flags_appearance_change,
)
from monitor_agents.loops.scene_support import (
    coerce_uuid,
    map_action_type,
)
from monitor_agents.services.persistence_service import PersistenceService
from monitor_agents.services.roleplay_error_recorder import RoleplayErrorRecorder
from monitor_agents.loops.story_loop import StoryState
from monitor_agents.narrator.agent import compute_pacing
from monitor_data.schemas.roleplay_errors import RoleplayErrorCategory, RoleplayErrorSource
from monitor_data.tenancy import owner_scoped

log = structlog.get_logger()

logger = logging.getLogger(__name__)
_SCENE_GRAPH_TEMPLATE: StateGraph | None = None

# Channels that accumulate across turns. Each turn is a new graph run on the same
# checkpoint thread, and any channel in the run's input overwrites the checkpoint,
# so these must stay out of it. Every other channel starts each turn fresh.
_CARRIED_CHANNELS = frozenset(
    {
        "turns_count",
        "total_minutes_passed",
        "pending_proposals",
        "pending_roll",
        "established_facts",
        "image_suggestions",
        "combat_state",
        # Who acted in this scene so far. Accumulated by ``narrate``; the
        # scene end needs it to tell an NPC who was there from an NPC who
        # never got a word in.
        "scene_actors",
    }
)

# Resolutions that leave a proposed roll open: they answer a question or ask for
# one, without acting on the fiction.
_KEEPS_PENDING_ROLL = frozenset({"oracle", "rag_lookup", "forced_narrative_clarification"})


def _timed_node(fn):
    """Log per-span wall time for a scene-loop node (T-091 profiling).

    Emits a single grep-able line: ``SCENE_SPAN <node>=<ms>ms``. Profiling
    overhead is a perf_counter pair — negligible — so it's safe to leave on.
    """

    @functools.wraps(fn)
    async def _wrapper(state: SceneState) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            return await fn(state)
        finally:
            logger.info("SCENE_SPAN %s=%.0fms", fn.__name__, (time.perf_counter() - t0) * 1000)

    return _wrapper


# End-to-end turn-latency target (docs/architecture/LATENCY_OPTIMIZATION_PLAN.md).
# STATUS.md's "< 40s per turn" is a p95 target; turns past it get a warning.
_DEFAULT_TURN_LATENCY_TARGET_S = 40.0


def turn_latency_target_s() -> float:
    """Per-turn latency target in seconds, overridable via MONITOR_TURN_LATENCY_TARGET_S."""
    raw = os.environ.get("MONITOR_TURN_LATENCY_TARGET_S", "").strip()
    if not raw:
        return _DEFAULT_TURN_LATENCY_TARGET_S
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_TURN_LATENCY_TARGET_S
    return value if value > 0 else _DEFAULT_TURN_LATENCY_TARGET_S


def _record_turn_latency(scene_id: UUID, elapsed_s: float) -> float:
    """Emit the end-to-end turn lines for one SceneLoop.run (L1).

    Logs ``SCENE_TURN_MS`` (grep-able, like SCENE_SPAN), observes the
    ``scene.turn_ms`` histogram, and warns ``TURN_OVER_TARGET`` when the turn
    exceeds the target. Returns the elapsed milliseconds.
    """
    from monitor_agents.utils.metrics import metrics

    elapsed_ms = elapsed_s * 1000.0
    logger.info("SCENE_TURN_MS scene=%s %.0fms", scene_id, elapsed_ms)
    metrics.observe("scene.turn_ms", elapsed_ms)
    target_s = turn_latency_target_s()
    if elapsed_s > target_s:
        logger.warning(
            "TURN_OVER_TARGET scene=%s ms=%.0f target_s=%.0f",
            scene_id,
            elapsed_ms,
            target_s,
        )
    return elapsed_ms


# =============================================================================
# STATE SCHEMA
# =============================================================================


# Task 9 (fix round 1): module-level registry of durable suggestion histories
# keyed by ``scene_id``. ``state.image_suggestions`` resets on every
# ``SceneLoop.run`` (LangGraph checkpoints the channel but the per-call seed
# is empty), so this registry is the in-memory cross-turn store. Entries are
# inserted when ``SceneLoop`` is constructed and removed when
# ``pop_scene_loop`` evicts the cached loop. On process restart the registry
# is empty; the cap is relaxed for that one first turn (see the call site
# in ``narrate``), which is acceptable because the underlying checkpointer
# also restores ``state.image_suggestions`` and we union the two sources.
_IMAGE_SUGGESTION_HISTORY: dict[UUID, list[ImageSuggestion]] = {}


def _first_location_entity(entity_context: Any) -> dict[str, Any] | None:
    """Return the first location-typed entity in ``entity_context``, or None.

    Used by ``narrate`` to derive ``location_name`` for the location_change
    trigger when ``state.turn_context`` is not populated.
    """
    if not isinstance(entity_context, (list, tuple)):
        return None
    for entity in entity_context:
        if not isinstance(entity, dict):
            continue
        etype = str(entity.get("entity_type") or entity.get("type") or "").lower()
        if etype in {"location", "place", "region"}:
            return entity
    return None


async def _load_story_state(state: SceneState) -> StoryState | None:
    """Read the story's persisted state from its MongoDB checkpoint.

    The story's arc lives in the checkpoint, not in this process, so reading
    it on every turn is what makes a backend restart change nothing the
    Narrator sees. A story with no checkpoint yet keeps the state it was
    given.
    """
    if state.universe_id is None:
        # No universe to anchor the checkpoint read on — a scene without one
        # keeps the story state it was given instead of reading a foreign
        # story's checkpoint.
        logger.debug("Scene %s has no universe; skipping the story checkpoint read", state.scene_id)
        return None
    try:
        from monitor_agents.loops.story_loop import StoryLoop

        loop = StoryLoop(story_id=state.story_id, universe_id=state.universe_id, owner_id=state.owner_id)
        values = await loop.load_checkpoint_state()
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _load_story_state)
        logger.debug("Could not read the story checkpoint for %s: %s", state.story_id, exc)
        return None

    if not values:
        return None

    try:
        persisted = StoryState.model_validate(values)
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _load_story_state)
        logger.debug("Story checkpoint for %s did not validate: %s", state.story_id, exc)
        return None

    # The player's stated premise belongs to the session, not to the
    # checkpoint; keep it when the checkpoint does not carry one.
    if state.story_state is not None and state.story_state.story_premise:
        if not persisted.story_premise:
            persisted = persisted.model_copy(update={"story_premise": state.story_state.story_premise})
    return persisted


def _is_flashback(temporal_mode: Any) -> bool:
    """True when a scene is set outside the story's present."""
    mode = str(getattr(temporal_mode, "value", temporal_mode) or "").strip().lower()
    return mode in {"flashback", "flash_back", "dream", "memory"}


def _scene_actors_with(previous: list[str] | None, actor_id: UUID | None) -> list[str]:
    """The scene's actors so far, with this turn's actor added.

    The list accumulates across the scene (it is a carried channel), so the
    scene end can tell the characters who were present but never spoke.
    """
    actors = [str(a) for a in (previous or []) if str(a).strip()]
    if actor_id is not None:
        key = str(actor_id)
        if key not in actors:
            actors.append(key)
    return actors


def _scene_transcript(state: SceneState) -> str:
    """The scene's prose so far: the recorded turns plus the current
    narration — the text the scene-end memory pass reads (join Task 2)."""
    parts: list[str] = []
    for turn in state.previous_turns or []:
        if not isinstance(turn, dict):
            continue
        text = str(turn.get("text") or "").strip()
        if not text:
            continue
        speaker = str(turn.get("speaker") or "").strip()
        parts.append(f"{speaker}: {text}" if speaker else text)
    current = str(state.narrative_text or "").strip()
    if current and current not in parts:
        parts.append(current)
    return "\n\n".join(parts)


def _to_uuid(raw: Any) -> UUID | None:
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _memory_create(
    state: SceneState,
    entry: dict[str, Any],
    *,
    owner_id: UUID,
    universe_id: UUID,
    witness_ids: list[str],
) -> Any:
    """Build the ``MemoryCreate`` for one extracted memory entry.

    Shared by the per-turn ``persist_memories_node`` and the scene-end pass
    in ``complete_current_scene``, so both store the same shape: owner
    ``entity_id``, ``universe_id``, typed ``witnesses`` plus the metadata
    carriers, and the in-world ``time_ref``.
    """
    from monitor_data.schemas.memories import MemoryCreate

    raw_importance = entry.get("importance", 5)
    try:
        importance_float = float(raw_importance)
    except (TypeError, ValueError):
        importance_float = 5.0
    importance_float = importance_float / 10.0 if importance_float > 1 else importance_float
    try:
        valence = float(entry.get("emotional_valence", 0.0))
    except (TypeError, ValueError):
        valence = 0.0
    metadata: dict[str, Any] = {
        "story_id": str(state.story_id),
        # Witnesses also ride in metadata: today's mongodb_create_memory
        # persists ``metadata`` verbatim while the typed ``witnesses`` column
        # is stored alongside it (see the Phase 4 report).
        "witnesses": witness_ids,
        "viewpoint_entity_id": str(owner_id),
    }
    # The memory records when it happened in the world's own clock (Phase 3
    # Task 6), so it can be placed on a timeline later.
    time_raw = entry.get("time_ref") or state.time_ref
    if time_raw is not None:
        metadata["time_ref"] = time_raw.isoformat() if isinstance(time_raw, datetime) else str(time_raw)
    return MemoryCreate(
        universe_id=universe_id,
        entity_id=owner_id,
        scene_id=state.scene_id,
        text=str(entry.get("text") or "").strip(),
        importance=min(1.0, max(0.0, importance_float)),
        emotional_valence=max(-1.0, min(1.0, valence)),
        witnesses=[u for u in (_to_uuid(w) for w in witness_ids) if u is not None],
        metadata=metadata,
    )


def _stamp_time_ref(proposal: dict[str, Any], when: datetime) -> dict[str, Any]:
    """Stamp a proposal with the in-world time it was made at.

    CanonKeeper writes every fact and event from a proposal with this
    ``time_ref``, so the canon carries the world's own clock. A proposal
    that already carries a time keeps it.
    """
    stamped = dict(proposal)
    stamped.setdefault("time_ref", when.isoformat())
    for key in ("content", "payload"):
        payload = stamped.get(key)
        if isinstance(payload, dict):
            copied = dict(payload)
            copied.setdefault("time_ref", when.isoformat())
            stamped[key] = copied
    return stamped


async def _validate_flashback(
    state: SceneState,
    *,
    scene_time: datetime | None,
) -> list[dict[str, Any]]:
    """Check a flashback scene against the canon's chronology.

    Returns the warnings the check raised. A scene that cannot be checked
    (no universe, no time) raises nothing; a check that fails outright is
    recorded and the scene still closes.
    """
    if state.universe_id is None or scene_time is None:
        return []

    from monitor_agents.temporal_validation import validate_scene_revision

    try:
        from monitor_agents.loops.story_loop import _read_scene_turns

        turns = await _read_scene_turns(state.scene_id)
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _validate_flashback)
        logger.debug("Could not read the turns of scene %s: %s", state.scene_id, exc)
        turns = []

    scene_text = "\n".join(
        str(turn.get("text") or turn.get("content") or "") for turn in turns if isinstance(turn, dict)
    ).strip()
    if not scene_text:
        scene_text = state.narrative_text or ""

    factory = get_agent_factory()
    canonkeeper = factory.create_canonkeeper()

    try:
        result = await validate_scene_revision(
            scene_id=state.scene_id,
            universe_id=state.universe_id,
            story_id=state.story_id,
            scene_time_ref=scene_time,
            scene_text=scene_text,
            proposals=list(state.pending_proposals or []),
            canonkeeper=canonkeeper,
        )
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _validate_flashback)
        await RoleplayErrorRecorder.record(
            source=RoleplayErrorSource.SCENE_LOOP,
            category=RoleplayErrorCategory.UNKNOWN,
            message=f"Temporal validation of flashback scene {state.scene_id} failed: {exc}",
            fatal=False,
            universe_id=state.universe_id,
            story_id=state.story_id,
            scene_id=state.scene_id,
        )
        return []

    warnings = list(result.get("warnings") or [])
    warnings.extend(
        violation
        for violation in (result.get("violations") or [])
        if str(violation.get("severity") or "").lower() in {"warning", "info"}
    )
    return warnings


class SceneState(BaseModel):
    """Typed state that flows through every scene-loop node."""

    # Identifiers
    scene_id: UUID
    story_id: UUID
    universe_id: UUID | None = None
    gm_profile_id: UUID | None = None
    gm_profile: dict[str, Any] | None = None
    # Acting owner (multi-tenancy), carried on state so nested loops and
    # tool calls can forward it explicitly (monitor_data.tenancy).
    owner_id: str | None = None

    # Context (built in load_context, read-only thereafter)
    entity_context: list[dict[str, Any]] = Field(default_factory=list)
    memory_context: list[dict[str, Any]] = Field(default_factory=list)
    lorebook_context: list[str] = Field(default_factory=list)
    previous_turns: list[dict[str, Any]] = Field(default_factory=list)
    # Raw game-system document loaded from MongoDB — consumed by GameSystemRuntime in resolver/narrator
    game_context: dict[str, Any] = Field(default_factory=dict)
    source_profile: dict[str, Any] = Field(default_factory=dict)
    # Mechanical resolution mode for this session (set at session start, immutable during play)
    # "narrative" | "dice_standard" | "dice_game_system"
    play_mode: str = Field(default="dice_game_system")
    # Explicit game system selected for the session, if any.
    system_id: str | None = Field(default=None)
    pack_id: str | None = Field(default=None)
    system_source_type: str | None = Field(default=None)
    system_source_id: str | None = Field(default=None)
    # Tone for this session — drives Narrator voice (dramatic/grim/horror/heroic/mystery/adventure)
    session_tone: str = Field(default="dramatic")
    tension_score: float = Field(default=0.5)
    # Deterministic pacing signal (tempo 0..1 + phase). Set in load_context.
    pacing: dict[str, Any] = Field(default_factory=lambda: {"tempo": 0.5, "phase": "setup"})
    # NPC profiles fetched per scene (entity_id -> dict). Rendered by Narrator
    # into the NPC STATE block; never reset across turns.
    npc_profiles: dict[str, Any] = Field(default_factory=dict)
    # The scene cast: who is present, who controls whom, who is speaking.
    # Set on every turn from the session roster, so the GM and the Narrator
    # read the same roster before and after a backend restart.
    cast: Cast | None = None
    # Entity ids that acted in this scene so far (accumulated across turns).
    scene_actors: list[str] = Field(default_factory=list)
    # Open foreshadowing items for the current scene (loaded in load_context).
    scene_foreshadowing_open: list[dict[str, Any]] = Field(default_factory=list)
    # Optional one-line recap from the previous scene. Rendered once at scene
    # start; cleared after first use.
    opening_recap: str = ""

    # Dice roll mode for this turn — normal, advantage, or disadvantage
    roll_mode: str = Field(default="normal")

    # Task 9 (fix round 1): durable scene turn count. ``turns_count`` resets
    # per ``SceneLoop.run`` call because LangGraph checkpoints the channel
    # value rather than incrementing it, so anything that needs a stable
    # across-call cadence (suggestion windows, pacing phase for the climax
    # trigger) must read this field instead. Populated in ``load_context``
    # from ``mongodb_get_recent_turns`` (best-effort; defaults to
    # ``turns_count`` when the Mongo read fails).
    durable_turn_count: int = 0

    # Current turn
    user_input: str | None = None
    actor_id: UUID | None = None
    actor_context: dict[str, Any] | None = None
    turn_id: UUID | str | None = None
    resolution_id: UUID | str | None = None

    # Resolution from Resolver
    resolution: dict[str, Any] | None = None
    combat_result: dict[str, Any] | None = None
    # The GMVerdict that produced this resolution — carries the GM's
    # narrative_draft. The Narrator refines this draft against the
    # outcome; None when GMAgent didn't run (oracle / narrative mode /
    # GMAgent fell through to its seed).
    gm_verdict: Any | None = None

    # Narrative output from Narrator
    narrative_text: str | None = None
    # Set when the Narrator fell back to the GM's raw draft because its
    # own LLM call hit a provider-level failure (rate limit, quota, auth).
    # {"error_class": str, "message": str} or None. Surfaced to the
    # frontend so the player sees why this turn feels flatter than usual.
    degraded: dict[str, Any] | None = None
    # End-to-end wall time of this turn's SceneLoop.run, set by run() itself
    # (L1, LATENCY_OPTIMIZATION_PLAN.md). Not set by any node.
    turn_latency_ms: float | None = None

    # Resource engine outputs (Fase Alto)
    pending_spends: list[dict[str, Any]] = Field(default_factory=list)
    threshold_events: list[dict[str, Any]] = Field(default_factory=list)
    injected_narrative_events: list[dict[str, Any]] = Field(default_factory=list)
    resource_deltas: list[dict[str, Any]] = Field(default_factory=list)

    working_state: dict[str, Any] = Field(default_factory=dict)
    scene_checkpoint: dict[str, Any] = Field(default_factory=dict)
    total_minutes_passed: int = 0

    # Staged proposals (pending canonization)
    pending_proposals: list[dict[str, Any]] = Field(default_factory=list)

    # Flow control
    scene_complete: bool = False
    # Set by ``SceneLoop.finalize`` so the graph closes the scene without
    # resolving or narrating an empty turn first.
    finalize_requested: bool = False
    turns_count: int = 0
    max_turns: int = 50  # safety ceiling per scene

    # Temporal context (P-14)
    temporal_mode: str = Field(default="present")
    time_ref: datetime | None = None

    # Memory extraction (Task 4)
    memories_to_persist: list[dict[str, Any]] = Field(default_factory=list)

    # Story state (Task 2)
    story_state: StoryState | None = None

    # Session-Zero table agreements (lines and veils). Empty lists mean no
    # constraints; the resolver/narrator must still respect them when set.
    agreements_lines: list[str] = Field(default_factory=list)
    agreements_veils: list[str] = Field(default_factory=list)

    # ── Turn Context & Coherence (narrative coherence fixes) ──
    # Deterministic context summary from ContextAssembly._summarise_context.
    # Computed by assemble() but previously discarded by load_context.
    context_summary: str = ""
    # Structured turn context (position, interactables, NPCs, established facts).
    # Built by the build_turn_context node (when available) or None.
    turn_context: dict[str, Any] | None = None
    # Pending roll from a previous turn (propose_roll with success=pending).
    # When set, the resolver must not classify the next action as trivial.
    pending_roll: dict[str, Any] | None = None
    # Optional next-move suggestions from the Narrator (rendered as chips).
    suggested_actions: list[str] = Field(default_factory=list)
    # Deterministic "generate an image?" hints (Task 9). Accumulated over the
    # scene so the heuristics can dedupe and cap; each carries source_turn_id
    # so the frontend renders only the latest turn's chips. Pure data — the
    # agents layer never pushes these over a WebSocket itself.
    image_suggestions: list[ImageSuggestion] = Field(default_factory=list)
    # Established facts extracted from narration (for continuity tracking).
    established_facts: list[str] = Field(default_factory=list)
    # Facts the player asserted out of character. Merged into established_facts
    # at the start of each turn, ahead of the facts extracted from narration.
    director_notes: list[str] = Field(default_factory=list)
    # OOC table talk (Q&A pairs) from the session, rendered by the Narrator.
    ooc_exchanges: list[dict[str, Any]] = Field(default_factory=list)
    # Raw recent chat tail (IC + OOC, labeled) rendered by the Narrator.
    recent_chat: list[dict[str, Any]] = Field(default_factory=list)
    # Consistency violations detected by check_consistency node.
    consistency_violations: list[dict[str, Any]] = Field(default_factory=list)
    # Temporal warnings raised when a flashback scene is checked against the
    # canon's chronology before it is canonized.
    temporal_warnings: list[dict[str, Any]] = Field(default_factory=list)
    # Active multi-turn tactical combat state carried across SceneLoop.run calls.
    combat_state: dict[str, Any] | None = None

    @classmethod
    def __pydantic_init_subclass__(cls, **kwargs: Any) -> None:
        super().__pydantic_init_subclass__(**kwargs)

    def model_post_init(self, __context: Any) -> None:
        if isinstance(self.gm_verdict, dict):
            from monitor_agents.gm_tools.contracts import GMVerdict

            try:
                self.gm_verdict = GMVerdict.from_dict(self.gm_verdict)
            except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in model_post_init)
                log.debug("gm_verdict dict rehydration failed", exc_info=True)


# =============================================================================
# NODES
# =============================================================================


@_timed_node  # type: ignore[untyped-decorator]
async def load_context(state: SceneState) -> dict[str, Any]:
    """
    S1: Load neo4j entities, mongodb turns, qdrant memories, and game system into state.

    Write: nothing (read-only node).
    """
    from monitor_data.schemas.scenes import SceneCreate

    from monitor_agents.utils.db_readers import (
        mongodb_create_scene,
        mongodb_get_scene,
        run_sync_read,
    )

    temporal_mode = state.temporal_mode
    time_ref = state.time_ref
    universe_id = None  # ensure defined for all code paths below

    try:
        scene = await run_sync_read(mongodb_get_scene, state.scene_id)  # type: ignore[var-annotated]
        if scene:
            universe_id = scene.universe_id
            # P-14: Rehydrate temporal context from MongoDB record
            # mongodb_get_scene returns a Pydantic model (SceneResponse)
            temporal_mode = getattr(scene, "temporal_mode", "present")
            time_ref = getattr(scene, "time_ref", None)
        elif state.universe_id:
            # Story must exist in Neo4j for mongodb_create_scene to work
            factory = get_agent_factory()
            ck = factory.create_canonkeeper()
            try:
                await ck.create_story(
                    story_id=state.story_id,
                    universe_id=state.universe_id,
                    title="CLI Solo Play Story",
                )
            except Exception as e:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in load_context)
                logger.info(f"Story creation skipped/failed (might already exist): {e}")

            # Create the scene if it doesn't exist and we have a universe_id
            logger.info(
                "Bootstrapping scene %s in universe %s",
                state.scene_id,
                state.universe_id,
            )
            await run_sync_read(
                mongodb_create_scene,
                SceneCreate(
                    scene_id=state.scene_id,
                    story_id=state.story_id,
                    universe_id=state.universe_id,
                    title="New Scene",
                    status="active",
                ),
            )
            universe_id = state.universe_id
    except Exception as exc:
        logger.error(f"Scene bootstrap/load failed: {exc}", exc_info=True)
        await RoleplayErrorRecorder.record(
            source=RoleplayErrorSource.SCENE_LOOP,
            category=RoleplayErrorCategory.SCENE_BOOTSTRAP_FAILED,
            message=str(exc),
            fatal=True,
            universe_id=universe_id,
            story_id=state.story_id,
            scene_id=state.scene_id,
        )
        # Continue anyway, but this might fail later if scene is required
        pass

    factory = get_agent_factory()
    agent = factory.create_context_assembly()

    # The story's own state (arc, ledger, in-game clock) is read from its
    # MongoDB checkpoint on every turn, so a restart between two turns
    # changes nothing the Narrator sees.
    persisted_story_state = await _load_story_state(state)
    story_state = persisted_story_state or state.story_state
    # A clock not yet seeded is a placeholder, not a date: facts were dated 1000-01-01.
    in_game_time = story_state.known_time if story_state is not None else None
    # A flashback keeps the time the scene was written for; every other
    # scene runs at the story's clock.
    if time_ref is None:
        time_ref = in_game_time

    context = await agent.assemble(
        scene_id=state.scene_id,
        story_id=state.story_id,
        player_action=state.user_input,
        universe_id=str(universe_id) if universe_id else None,
        system_id=state.system_id,
        system_source_type=state.system_source_type,
        system_source_id=state.system_source_id,
        pack_id=state.pack_id,
        actor_context=state.actor_context,
        check_time=time_ref,
    )

    # G3: Check token budget and compress context if needed
    context = await agent.check_and_compress_if_needed(context, player_action=state.user_input or "")

    # Load GM profile if missing but ID exists
    gm_profile = state.gm_profile
    if not gm_profile and state.gm_profile_id:
        try:
            from monitor_data.tools.mongodb_tools import mongodb_get_gm_profile

            profile_res = mongodb_get_gm_profile(state.gm_profile_id)
            if profile_res:
                gm_profile = profile_res.model_dump()
        except Exception as e:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in load_context)
            logger.warning("Failed to load GM profile %s: %s", state.gm_profile_id, e)
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.SCENE_LOOP,
                category=RoleplayErrorCategory.UNKNOWN,
                message=str(e),
                fatal=False,
                universe_id=universe_id,
                story_id=state.story_id,
                scene_id=state.scene_id,
            )

    # Fetch the character's working state for the ResourceEngine
    working_state_dict = {}
    if state.actor_id and state.scene_id:
        try:
            from monitor_data.tools.mongodb_tools import mongodb_get_working_state

            ws_res = await run_sync_read(mongodb_get_working_state, state.actor_id, state.scene_id)  # type: ignore[var-annotated]
            if ws_res and getattr(ws_res, "state", None):
                # ResourceEngine expects a FLAT resource dict ({"Blood Pool": {current,max}, ...}),
                # not the full CharacterWorkingState. The full model_dump nests resources under a
                # "resources" key, so the engine never found them and emitted no deltas. Pass the
                # flat resource snapshot directly.
                working_state_dict = dict(ws_res.state.resources or {})
        except Exception as e:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in load_context)
            logger.warning("Failed to load working state for actor %s: %s", state.actor_id, e)
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.SCENE_LOOP,
                category=RoleplayErrorCategory.UNKNOWN,
                message=str(e),
                fatal=False,
                universe_id=universe_id,
                story_id=state.story_id,
                scene_id=state.scene_id,
                entity_id=state.actor_id,
            )

    # Fetch NPC profiles for entities in this scene (Task 4). Best-effort:
    # any failure leaves npc_profiles empty and the NPC STATE block degrades.
    npc_profiles: dict[str, Any] = {}
    try:
        entity_ids = [UUID(str(e["id"])) for e in context.get("entities", []) if isinstance(e, dict) and e.get("id")]
        if entity_ids:
            from monitor_data.tools.mongodb_tools.npc_profiles import mongodb_get_npc_profiles_by_entities

            profiles: list = await run_sync_read(
                mongodb_get_npc_profiles_by_entities,
                entity_ids,
            )
            # Profiles don't carry a name; the entity does.
            names = {str(e.get("id")): e.get("name") for e in context.get("entities", []) if isinstance(e, dict)}
            npc_profiles = {
                str(p.entity_id): {
                    **p.model_dump(mode="json"),
                    "name": names.get(str(p.entity_id)) or p.model_dump(mode="json").get("name"),
                }
                for p in profiles
            }
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in load_context)
        logger.warning("load_context: npc profile fetch failed: %s", exc)

    # Fetch open foreshadowing (Task 6). Best-effort: failure leaves the block silent.
    open_foreshadowing: list[dict[str, Any]] = []
    try:
        from monitor_data.tools.mongodb_tools import mongodb_list_open_foreshadowing

        items: list = await run_sync_read(
            mongodb_list_open_foreshadowing,
            state.scene_id,
            state.story_id,
            limit=5,
        )
        open_foreshadowing = [r.model_dump(mode="json") for r in items]
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in load_context)
        logger.debug("load_context: foreshadowing fetch failed: %s", exc)

    # Task 9 (fix round 1): compute the durable scene turn count from Mongo
    # so cadence and pacing don't reset when ``state.turns_count`` is rebuilt
    # fresh on each ``SceneLoop.run`` call. Best-effort: falls back to
    # ``state.turns_count`` when the read fails.
    durable_turn_count = int(state.turns_count or 0)
    try:
        from monitor_data.tools.mongodb_tools import mongodb_get_recent_turns

        durable_turns: list[Any] = await run_sync_read(
            mongodb_get_recent_turns,
            state.scene_id,
            999,
        )
        if durable_turns:
            durable_turn_count = max(durable_turn_count, len(durable_turns))
    except Exception as exc:  # noqa: BLE001 — best-effort, see comment above
        logger.debug("load_context: durable turn count fetch failed: %s", exc)

    # The ledger and the canon reach the GM and the Narrator exactly once
    # each (join task 12). The ledger's one-line history travels on the GM's
    # established-facts channel (``source_profile`` — the resolver forwards
    # it to GMAgent, the GM's only history channel), while the Narrator reads
    # the ledger from the story state's CAMPAIGN LEDGER block: injecting the
    # one-liners into the shared established facts too repeated the
    # campaign's history in the narrator's prompt. The canon's current
    # statements go to both. Everything is de-duplicated against what the
    # carried channel already holds, so a fact is never repeated per turn.
    ledger_lines = [
        f"Scene {entry.get('scene_index', '?')}: {str(entry.get('summary') or '').strip()}"
        for entry in context.get("story_ledger", []) or []
        if isinstance(entry, dict) and str(entry.get("summary") or "").strip()
    ]
    canon_statements = [
        str(fact.get("statement") or "").strip()
        for fact in context.get("facts", []) or []
        if isinstance(fact, dict) and str(fact.get("statement") or "").strip()
    ][-8:]

    source_profile = dict(context.get("source_profile", {}) or {})
    prior_sp_facts = [f for f in source_profile.get("established_facts") or [] if isinstance(f, str)]
    source_profile["established_facts"] = [
        *prior_sp_facts,
        *[line for line in ledger_lines if line not in prior_sp_facts],
    ]
    prior_facts = [
        f
        for f in state.established_facts
        if f not in state.director_notes and not f.startswith((WORLD_NOW, WORLD_LAWS, WORLD_LORE))
    ]
    world_now = await _world_now(universe_id)
    world_laws = await _world_laws(universe_id)
    world_lore = await _world_lore(universe_id, time_ref)
    known = {*state.director_notes, *prior_facts}

    updates: dict[str, Any] = {
        "entity_context": context.get("entities", []),
        "memory_context": context.get("memories", []),
        "lorebook_context": context.get("lorebook_entries", []),
        "previous_turns": context.get("turns", []),
        "game_context": context.get("game_system", {}),
        "source_profile": source_profile,
        "working_state": working_state_dict,
        "gm_profile": gm_profile,
        "universe_id": universe_id,
        "temporal_mode": temporal_mode,
        "time_ref": time_ref,
        "context_summary": context.get("summary", ""),
        "pacing": compute_pacing(durable_turn_count, len(state.pending_proposals or [])),
        "durable_turn_count": durable_turn_count,
        "npc_profiles": npc_profiles,
        "scene_foreshadowing_open": open_foreshadowing,
        "established_facts": [
            *state.director_notes,
            *prior_facts,
            *[stmt for stmt in canon_statements if stmt not in known],
            # Last, because the Narrator keeps the most recent facts, and the
            # GM only the last 20: a book's laws fell out behind its facts.
            *([world_lore] if world_lore else []),
            *([world_laws] if world_laws else []),
            *([world_now] if world_now else []),
        ],
    }

    # The story's ledger travels on the story state, so the Narrator reads
    # it on every turn of the scene. The context assembly already fitted it
    # to the budget: the last entries in full, the older ones as one line.
    if story_state is not None:
        ledger_entries = [entry for entry in (context.get("story_ledger") or []) if isinstance(entry, dict)]
        updates["story_state"] = story_state.model_copy(
            update={"ledger_entries": ledger_entries or list(story_state.ledger_entries)}
        )

    return updates


@_timed_node  # type: ignore[untyped-decorator]
async def resolve_action(state: SceneState) -> dict[str, Any]:
    """
    S3: Resolver evaluates the user action and produces a ResolutResolverOutcome.

    Writes: ProposedChange documents to MongoDB (via MCP tool).
    """
    if not state.user_input:
        return {"resolution": None}
    if state.resolution is not None:
        proposals = state.resolution.get("proposals", [])
        return {
            "resolution": state.resolution,
            "pending_proposals": state.pending_proposals + proposals,
            # A submitted roll settles whatever roll was on offer.
            "pending_roll": None,
        }

    factory = get_agent_factory()
    resolver = factory.create_resolver()
    from monitor_agents.cast import cast_from_state

    # resolve_turn returns (resolution_dict, gm_verdict) — the verdict
    # carries the GM's narrative_draft so the Narrator downstream can
    # refine it against the outcome. We pop the internal "_gm_verdict"
    # key from the dict to keep state.resolution clean.
    # The resolver/GMAgent read established facts from source_profile, so
    # merge the player's director notes in there as well.
    source_profile = dict(state.source_profile or {})
    if state.established_facts:
        source_profile["established_facts"] = [
            *state.established_facts,
            *[f for f in source_profile.get("established_facts") or [] if f not in state.established_facts],
        ]

    resolution, gm_verdict = await resolver.resolve_turn(
        scene_id=str(state.scene_id),
        user_input=state.user_input,
        context={
            "entities": state.entity_context,
            "turns": state.previous_turns,
            "source_profile": source_profile,
            "universe_id": str(state.universe_id) if state.universe_id else None,
            "actor_id": str(state.actor_id) if state.actor_id else None,
            "actor": state.actor_context,
            "pending_roll": state.pending_roll,
            # Who is who (Phase 4 Task 1): the GM reads the cast so it never
            # acts or speaks for a character the user controls.
            "cast": cast_from_state(state).model_dump(mode="json"),
            "agreements": {
                "lines": list(state.agreements_lines or []),
                "veils": list(state.agreements_veils or []),
            },
        },
        game_context=state.game_context,
        play_mode=state.play_mode,
        roll_mode=state.roll_mode,
        tension_score=state.tension_score,
    )
    resolution.pop("_gm_verdict", None)
    proposals = resolution.get("proposals", [])
    if state.universe_id:
        for p in proposals:
            p["universe_id"] = str(state.universe_id)
            if "content" in p and isinstance(p["content"], dict):
                p["content"]["universe_id"] = str(state.universe_id)

    # Pending roll state machine: when the resolver returns propose_roll,
    # persist the roll spec so the next turn knows a roll is pending.
    # When the roll is resolved (not pending), clear it.
    new_pending_roll = state.pending_roll
    res_type = resolution.get("resolution_type")
    if res_type in ("propose_roll", "forced_narrative_pushback"):
        new_pending_roll = {
            "stat": resolution.get("stat"),
            "dc": resolution.get("difficulty_class"),
            "modifier": resolution.get("modifier"),
            "attribute_value": resolution.get("attribute_value"),
            "roll_mode": resolution.get("roll_mode") or state.roll_mode,
            "action": state.user_input,
            "resolution_type": res_type,
        }
    elif res_type not in _KEEPS_PENDING_ROLL:
        new_pending_roll = None

    return {
        "resolution": resolution,
        "gm_verdict": gm_verdict,
        "pending_proposals": state.pending_proposals + proposals,
        "pending_roll": new_pending_roll,
    }


@_timed_node  # type: ignore[untyped-decorator]
async def run_combat_node(state: SceneState) -> dict[str, Any]:
    """Resolve combat before narration and turn persistence."""
    resolution = state.resolution or {}
    prior = state.combat_state if isinstance(state.combat_state, dict) else None
    active = bool(prior and prior.get("combat_active"))
    awaiting_choice = resolution.get("resolution_type") in ("propose_roll", "forced_narrative_pushback")
    if not active and (
        awaiting_choice
        or not (resolution.get("subsystem_hint") == "combat" or resolution.get("action_type") == "combat")
    ):
        return {"combat_result": None}
    result = await _run_combat(
        scene_id=state.scene_id,
        story_id=state.story_id,
        user_input=state.user_input or "",
        entity_context=state.entity_context,
        game_context=state.game_context,
        source_profile=state.source_profile,
        gm_profile=state.gm_profile,
        session_tone=state.session_tone,
        prior_combat_state=prior if active else None,
        actor_id=state.actor_id,
    )
    return {
        "combat_result": result,
        "combat_state": (result or {}).get("checkpoint_state"),
        "pending_proposals": state.pending_proposals + list((result or {}).get("pending_proposals") or []),
    }


WORLD_NOW = "WORLD NOW"
WORLD_LAWS = "LAWS OF THIS WORLD"
WORLD_LORE = "THE SETTING AS IT STANDS"
_LORE_PAGE = 100
_LORE_CAP = 200


async def _world_now(universe_id: Any) -> str:
    """Who and what is in the world, and how it stands, in one line for the prompts.

    Read from the graph every turn, so the GM and the Narrator go by what play
    has changed: the dead stay dead, and a thing is with whoever holds it now.
    """
    if not universe_id:
        return ""
    from monitor_agents.utils.db_readers import run_sync_read
    from monitor_agents.utils.world_now import describe_world
    from monitor_data.tools.neo4j_tools import neo4j_world_now

    try:
        rows: list[dict[str, Any]] = await run_sync_read(neo4j_world_now, UUID(str(universe_id)))
    except Exception as exc:  # noqa: BLE001  # reason: the turn goes on without the reminder (in _world_now)
        logger.warning("load_context: the state of the world could not be read: %s", exc)
        return ""
    world = describe_world(rows)
    if not world:
        return ""
    return (
        f"{WORLD_NOW} (exact names and current state; being listed does not mean being present; this is how "
        "things stand now, over anything said before: a character marked dead is dead, cannot be met or spoken "
        "with, and anyone asked after them says so plainly): "
        f"{world}"
    )


async def _world_laws(universe_id: Any) -> str:
    """The world's canon laws, in one line, on every turn (P-8, I-4).

    They reached the GM only through a knowledge search that found none, and
    the newest canon facts, which a book's laws are not: a GM let a curfew
    pass that the book punishes with a hand.
    """
    if not universe_id:
        return ""
    from monitor_agents.utils.db_readers import run_sync_read
    from monitor_data.schemas.facts import AxiomFilter
    from monitor_data.tools.neo4j_tools import neo4j_list_axioms

    try:
        axioms: list[Any] = await run_sync_read(
            neo4j_list_axioms, AxiomFilter(universe_id=UUID(str(universe_id)), canon_level="canon", limit=200)
        )
    except Exception as exc:  # noqa: BLE001  # reason: the turn goes on without the laws (in _world_laws)
        logger.warning("load_context: the laws of the world could not be read: %s", exc)
        return ""
    laws = [str(getattr(a, "statement", "") or "").strip() for a in axioms or []]
    laws = [law for law in laws if law]
    if not laws:
        return ""
    return f"{WORLD_LAWS} (they hold unless play changes them; breaking one has consequences): " + " | ".join(laws)


async def _world_lore(universe_id: Any, time_ref: Any = None) -> str:
    """What the setting's source establishes and still holds, in one line, every turn (P-8, I-4).

    A book's law or currency is stored as an axiom in one ingestion and as a
    fact in another. Only axioms reached the GM, with the 8 newest canon
    facts, so a curfew or a coin stored as a fact never did. The source's
    facts are chosen by their authority, never by their kind or words, and
    only the ones that still hold: a thing taken in play is no longer where
    the book left it.
    """
    if not universe_id:
        return ""
    from monitor_agents.utils.db_readers import run_sync_read
    from monitor_data.schemas.base import Authority
    from monitor_data.schemas.facts import FactFilter
    from monitor_data.tools.neo4j_tools import neo4j_list_facts
    from monitor_data.tools.temporal_tools.fact_expiration import get_current_facts

    rows: list[dict[str, Any]] = []
    try:
        for offset in range(0, _LORE_CAP, _LORE_PAGE):
            page: list[Any] = await run_sync_read(
                neo4j_list_facts,
                FactFilter(
                    universe_id=UUID(str(universe_id)),
                    canon_level="canon",
                    authority=Authority.SOURCE,
                    limit=_LORE_PAGE,
                    offset=offset,
                ),
            )
            rows.extend(fact.model_dump(mode="json") for fact in page or [])
            if len(page or []) < _LORE_PAGE:
                break
    except Exception as exc:  # noqa: BLE001  # reason: the turn goes on without the setting (in _world_lore)
        logger.warning("load_context: the setting's facts could not be read: %s", exc)
        return ""
    if len(rows) >= _LORE_CAP:
        logger.warning(
            "load_context: the setting has %d facts or more; the GM gets the newest %d, older ones need the "
            "knowledge index",
            _LORE_CAP,
            _LORE_CAP,
        )
    check_time = time_ref if isinstance(time_ref, datetime) else datetime.now(UTC)
    current = get_current_facts(rows, check_time)
    lore = [str(fact.get("statement") or "").strip() for fact in current]
    lore = [line for line in lore if line]
    if not lore:
        return ""
    return f"{WORLD_LORE} (what the setting's source establishes, as it still holds): " + " | ".join(lore)


async def _world_change_proposals(
    state: SceneState, result: dict[str, Any], witness_ids: list[str]
) -> list[dict[str, Any]]:
    """The turn's world changes as proposals, saved so that none is lost (P-8, DL-5).

    Each one is stored pending with the turn as its evidence. A change that
    cannot be stored still travels in the scene state, so the scene's end can
    judge it.
    """
    from monitor_agents.utils.db_readers import run_sync_read
    from monitor_agents.canonkeeper.world_changes import parse_world_change
    from monitor_data.schemas.base import Authority, ProposalType
    from monitor_data.schemas.proposed_changes import Evidence, ProposedChangeCreate
    from monitor_data.tools.mongodb_tools import mongodb_create_proposed_change

    try:
        turn_id: UUID | None = UUID(str(result.get("turn_id") or ""))
    except ValueError:
        turn_id = None

    proposals: list[dict[str, Any]] = []
    for item in result.get("proposals") or []:
        proposal = parse_world_change(item) if isinstance(item, dict) else None
        if proposal is None:
            # Not a sentence about the world: left as it came, for the judge.
            proposals.append(item)
            continue
        content = proposal["content"]
        content["witnesses"] = list(witness_ids)
        content["evidence_refs"] = [f"scene:{state.scene_id}", *([f"turn:{turn_id}"] if turn_id else [])]
        proposal.update(proposal_id=str(uuid4()), authority="system", proposer="Narrator", scene_id=str(state.scene_id))
        if state.universe_id:
            content["universe_id"] = str(state.universe_id)
        try:
            created: Any = await run_sync_read(
                mongodb_create_proposed_change,
                ProposedChangeCreate(
                    scene_id=state.scene_id,
                    story_id=state.story_id,
                    turn_id=turn_id,
                    change_type=ProposalType(proposal["change_type"]),
                    proposal_type=proposal["proposal_type"],
                    content=content,
                    evidence=[Evidence(type="turn", ref_id=turn_id)] if turn_id else [],
                    confidence=0.9,
                    authority=Authority.SYSTEM,
                    proposer="Narrator",
                ),
            )
            proposal["proposal_id"] = str(created.proposal_id)
        except Exception as exc:  # noqa: BLE001  # reason: the change still travels in the scene state (in _world_change_proposals)
            logger.warning("narrate: world change could not be stored: %s", exc)
        proposals.append(proposal)
    return proposals


async def narrate(state: SceneState) -> dict[str, Any]:
    """
    S4/S5: Narrator generates GM prose and persists the turn to MongoDB.

    Writes: GM turn text to MongoDB (via MCP tool).

    Phase 4 (Tasks 1, 7-9): builds the cast (who is who + agency rule) and
    per-NPC scene context — recall, known facts, one-line intents — and hands
    all of it to the Narrator. Fact/event proposals are stamped with the
    cast's ``witnesses`` so who-knows-what can be enforced downstream.
    """

    factory = get_agent_factory()
    narrator = factory.create_narrator()

    # Phase 4: cast + per-NPC enrichment. Failures are recorded and the turn
    # proceeds without the enrichment — narration must not die for it.
    from monitor_agents.cast import cast_from_state

    cast = cast_from_state(state)
    npc_memories: dict[str, Any] = {}
    npc_facts: dict[str, Any] = {}
    npc_intents: list[dict[str, Any]] = []
    call_tool = getattr(narrator, "call_tool", None)
    if call_tool is not None and cast.gm_characters():
        try:
            from monitor_agents.npc_voice.agent import gather_npc_scene_context

            enrichment = await gather_npc_scene_context(
                call_tool,
                cast=cast,
                npc_profiles=state.npc_profiles,
                current_action=state.user_input or "",
                universe_id=str(state.universe_id) if state.universe_id else None,
            )
            npc_memories = enrichment.get("npc_memories") or {}
            npc_facts = enrichment.get("npc_facts") or {}
            npc_intents = enrichment.get("npc_intents") or []
        except Exception as exc:  # noqa: BLE001  # reason: recorded, turn continues without enrichment (in narrate)
            logger.warning("narrate: NPC scene enrichment failed: %s", exc)
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.SCENE_LOOP,
                category=RoleplayErrorCategory.UNKNOWN,
                message=f"npc_scene_enrichment_failed: {exc}",
                fatal=False,
                scene_id=state.scene_id,
            )

    result = await narrator.narrate_turn(
        scene_id=state.scene_id,
        user_input=state.user_input,
        resolution=state.resolution,
        gm_verdict=state.gm_verdict,
        context={
            "entities": state.entity_context,
            "memories": state.memory_context,
            "turns": state.previous_turns,
            "source_profile": state.source_profile,
            "actor": state.actor_context,
            "context_summary": state.context_summary,
            "turn_context": state.turn_context,
            "established_facts": state.established_facts,
            "ooc_exchanges": state.ooc_exchanges,
            "recent_chat": state.recent_chat,
            "pacing": state.pacing,
            "npc_profiles": state.npc_profiles,
            "combat_narrative": (state.combat_result or {}).get("narrative_text", ""),
            "scene_foreshadowing_open": state.scene_foreshadowing_open,
            # The recap opens the scene, so it only belongs on the first turn.
            "opening_recap": state.opening_recap if not state.durable_turn_count else "",
            "agreements": {
                "lines": list(state.agreements_lines or []),
                "veils": list(state.agreements_veils or []),
            },
            # Phase 4: who is who + agency rule, per-NPC recall/facts/intents.
            "cast": cast.model_dump(mode="json"),
            "npc_memories": npc_memories,
            "npc_facts": npc_facts,
            "npc_intents": npc_intents,
        },
        game_context=state.game_context,
        session_tone=state.session_tone,
        gm_profile=state.gm_profile,
        lorebook_context=state.lorebook_context,
        story_state=state.story_state,
    )
    PersistenceService.clear_scene_runtime_cache(state.scene_id)
    witness_ids = cast.witness_ids()
    proposals = await _world_change_proposals(state, result, witness_ids)
    if state.universe_id:
        for p in proposals:
            p["universe_id"] = str(state.universe_id)
            if "content" in p and isinstance(p["content"], dict):
                p["content"]["universe_id"] = str(state.universe_id)
    # Task 8: facts/events established in play carry the cast as witnesses.
    # Stamped on the proposal (which the ProposedChange document stores
    # verbatim) and inside content (the commit path's payload). The typed
    # ``witnesses`` field persists end to end now (join task 5), so the old
    # third carrier inside ``properties`` is gone — one field, two document
    # surfaces, no shadow copies.
    for p in proposals:
        change_type = str(p.get("change_type") or "").lower()
        if change_type not in {"fact", "event", "lore_fact"}:
            continue
        p["witnesses"] = list(witness_ids)
        content = p.get("content")
        if isinstance(content, dict):
            content["witnesses"] = list(witness_ids)

    narrative_text = result.get("narrative_text", "")
    minutes = result.get("minutes_elapsed", 0)

    # Task 9 (fix round 1): durable cross-turn bookkeeping. ``turn_number`` is
    # the 1-based position of THIS turn in the scene. We use
    # ``state.durable_turn_count`` (populated in load_context from Mongo) as
    # the primary source so cadence keeps working when ``state.turns_count``
    # resets per ``SceneLoop.run``. Previous-turns is the fallback when the
    # Mongo read failed.
    turn_number = (
        max(
            int(state.durable_turn_count or 0),
            len(state.previous_turns or []),
            int(state.turns_count or 0),
        )
        + 1
    )

    # Derive the heuristic's location_name and npcs_present from data narrate
    # actually has (entity_context + npc_profiles). ``state.turn_context`` is
    # never populated by any node today (no build_turn_context exists), so
    # building these signals here is what makes the location_change /
    # npc_entry triggers fire in production. ``derive_turn_signals`` is the
    # shared helper that does the entity-context derivation; npc_profiles
    # augments it with the resolved NPC names the heuristics need.
    derived_turn_context: dict[str, Any] = derive_turn_signals(
        state.entity_context,
        actor_id=state.actor_id,
    )
    if state.npc_profiles:
        # Prefer resolved NPC names from npc_profiles when available; only
        # append NPCs not already covered by the entity-context derivation.
        present_ids = {str(n.get("entity_id")) for n in derived_turn_context["npcs_present"]}
        for entity_id, profile in state.npc_profiles.items():
            if str(entity_id) == str(state.actor_id or ""):
                continue
            if str(entity_id) in present_ids:
                continue
            derived_turn_context["npcs_present"].append(
                {"entity_id": str(entity_id), "name": str(profile.get("name") or "")}
            )
    # If state.turn_context has explicit values, let them win (allows future
    # build_turn_context nodes to override the derived signals).
    if isinstance(state.turn_context, dict):
        for key in ("location_name", "npcs_present"):
            if key in state.turn_context:
                derived_turn_context[key] = state.turn_context[key]

    # Phase override: if the durable count is high enough that the climax
    # heuristic should fire, prefer the durable-derived phase over whatever
    # ``compute_pacing`` returned for ``turns_count`` (which resets per run
    # and always reports ``"setup"`` in production).
    effective_pacing: dict[str, Any] = dict(state.pacing or {})
    pending_proposal_count = len(state.pending_proposals or [])
    if turn_number >= 3 and pending_proposal_count >= 1 and float(effective_pacing.get("tempo") or 0.0) >= 0.7:
        effective_pacing["phase"] = "peak"

    # Union the in-memory registry (survives the per-run state reset) with
    # the checkpoint-restored channel, deduplicating by suggestion_id.
    registry_prior = _IMAGE_SUGGESTION_HISTORY.get(state.scene_id, [])
    seen_ids: set = set()
    prior_suggestions: list[ImageSuggestion] = []
    for s in [*registry_prior, *state.image_suggestions]:
        sid = getattr(s, "suggestion_id", None)
        if sid is None and isinstance(s, dict):
            sid = s.get("suggestion_id")
        if sid in seen_ids:
            continue
        seen_ids.add(sid)
        prior_suggestions.append(s if isinstance(s, ImageSuggestion) else ImageSuggestion.model_validate(s))

    new_suggestions = compute_image_suggestions(
        turn_id=str(result.get("turn_id") or ""),
        turn_number=turn_number,
        pacing=effective_pacing,
        turn_context=derived_turn_context,
        entity_context=state.entity_context,
        actor_id=state.actor_id,
        appearance_state_changed=resolution_flags_appearance_change(state.resolution),
        prior_suggestions=prior_suggestions,
    )

    # Persist the new suggestions into the in-memory registry so subsequent
    # turns in this process see them even when the per-run state seed is
    # empty. Capped at a safe upper bound to avoid unbounded growth across
    # long sessions (the per-scene cap inside the heuristic is the real cap).
    if new_suggestions:
        registry = _IMAGE_SUGGESTION_HISTORY.setdefault(state.scene_id, [])
        existing = {s.suggestion_id for s in registry}
        for s in new_suggestions:
            if s.suggestion_id not in existing:
                registry.append(s)
                existing.add(s.suggestion_id)
        if len(registry) > 64:
            del registry[:-64]

    return {
        "narrative_text": narrative_text,
        "pending_proposals": state.pending_proposals + proposals,
        "turns_count": state.turns_count + 1,
        "durable_turn_count": turn_number,
        "turn_id": result.get("turn_id"),
        "total_minutes_passed": state.total_minutes_passed + minutes,
        "suggested_actions": result.get("suggested_actions", []),
        # Who acted in this scene. The scene end needs the roster of the
        # characters who never spoke, to give them their own memory of it.
        "scene_actors": _scene_actors_with(state.scene_actors, state.actor_id),
        "image_suggestions": [
            *[s.model_dump(mode="json") for s in state.image_suggestions],
            *[s.model_dump(mode="json") for s in new_suggestions],
        ],
        "degraded": result.get("degraded"),
    }


async def extract_new_entities(state: SceneState) -> dict[str, Any]:
    """
    P-7 / On-the-fly creation: Detect new entities mentioned in narration.
    """
    factory = get_agent_factory()
    agent = factory.create_extractor()
    return await agent.extract_new_entities(
        narrative_text=state.narrative_text,
        entity_context=state.entity_context,
        game_context=state.game_context,
        universe_id=state.universe_id,
        pending_proposals=state.pending_proposals,
        resolution=state.resolution,
        scene_id=state.scene_id,
    )


async def extract_memories(state: SceneState) -> dict[str, Any]:
    """
    Task 4/6: Extract salient character memories from the narrative prose.

    Per turn this extracts for the acting/speaking character only (join
    Task 2 — one model call per turn, as before Phase 4). The cast members
    who never act in the scene get their own summary memory at scene end
    instead (``complete_current_scene``). Every memory is tagged with its
    owner ``entity_id``, ``universe_id``, and the cast witnesses.
    """
    factory = get_agent_factory()
    agent = factory.create_extractor()
    from monitor_agents.cast import cast_from_state

    cast = cast_from_state(state)
    return await agent.extract_memories(
        narrative_text=state.narrative_text,
        actor_context=state.actor_context,
        resolution=state.resolution,
        cast=[m.model_dump(mode="json") for m in cast.members],
        scene_id=state.scene_id,
        universe_id=state.universe_id,
    )


async def persist_turn_artifacts(state: SceneState) -> dict[str, Any]:
    """
    Persist a structured DL-24 resolution record tied to the newly created turn.

    This keeps per-turn mechanics queryable without relying on UI metadata blobs.
    """
    if not state.resolution or not state.turn_id:
        return {}

    resolution_type = str(state.resolution.get("resolution_type", "")).lower()
    if resolution_type == "propose_roll":
        return {}

    from monitor_data.schemas.resolutions import (
        ActionType,
        Effect,
        EffectType,
        Mechanics,
        Modifier,
        ResolutionCreate,
        ResolutionType,
        RollResult,
        SuccessLevel,
    )

    from monitor_agents.utils.db_readers import (
        mongodb_create_resolution,
        mongodb_update_turn_resolution,
        run_sync_read,
    )

    # T-092: the resolver emits free-form types (e.g. "trivial") that aren't in
    # the ResolutionType/SuccessLevel enums. A raw ResolutionType("trivial")
    # raised ValueError, the except returned {}, and persist_working_state
    # never ran — silently killing the HP/combat HUD. Coerce safely instead.
    _RESOLUTION_TYPE_ALIASES = {
        "trivial": "narrative",
        "auto": "narrative",
        "automatic": "deterministic",
        "skill": "dice",
        "roll": "dice",
        "opposed": "contested",
        "propose_roll": "dice",
    }

    def _safe_resolution_type(raw: str, forced: bool) -> ResolutionType:
        if forced:
            return ResolutionType.FORCED_NARRATIVE
        val = (raw or "narrative").strip().lower()
        val = _RESOLUTION_TYPE_ALIASES.get(val, val)
        try:
            return ResolutionType(val)
        except ValueError:
            return ResolutionType.NARRATIVE

    def _safe_success_level(raw: str) -> SuccessLevel:
        try:
            return SuccessLevel(str(raw or "success").strip().lower())
        except ValueError:
            return SuccessLevel.SUCCESS

    actor_uuid = coerce_uuid(
        state.actor_id,
        seed=f"monitor://scene/{state.scene_id}/actor/default",
    )
    turn_uuid = coerce_uuid(
        state.turn_id,
        seed=f"monitor://scene/{state.scene_id}/turn/{state.turn_id}",
    )

    modifier_value = int(state.resolution.get("modifier") or 0)
    stat_name = str(state.resolution.get("stat") or "relevant approach")
    roll_values = list((state.resolution.get("roll_detail") or {}).get("rolls") or [])
    natural = int(roll_values[0]) if roll_values else int(state.resolution.get("roll_total") or 0)

    mechanics = Mechanics(
        formula=str(state.resolution.get("roll_breakdown") or resolution_type or "narrative resolution")[:200],
        modifiers=(
            [
                Modifier(
                    source=stat_name,
                    value=modifier_value,
                    reason=f"Relevant modifier from {stat_name}",
                )
            ]
            if modifier_value
            else []
        ),
        target=state.resolution.get("difficulty_class"),
        roll=(
            RollResult(
                raw_rolls=roll_values or [natural],
                kept_rolls=roll_values or [natural],
                total=int(state.resolution.get("roll_total") or natural),
                natural=natural,
                critical=str(state.resolution.get("success_level")) == "critical_success",
                fumble=str(state.resolution.get("success_level")) == "critical_failure",
            )
            if resolution_type == "dice"
            else None
        ),
    )

    effects = [
        Effect(
            effect_type=EffectType.OTHER,
            target_id=actor_uuid,
            magnitude=0,
            description=str(effect).replace("_", " "),
        )
        for effect in (state.resolution.get("effects") or [])
    ]

    try:
        # The action field on ResolutionCreate is capped at 500 chars (full
        # prose belongs in the GM's narrative_text + the turn text, not in
        # this compact resolution record). Real-LLM players generate rich
        # in-voice prose that easily blows past 500 chars; truncate at the
        # schema boundary so the persistence layer never crashes the loop.
        raw_action = state.user_input or "(no action text)"
        if len(raw_action) > 500:
            raw_action = raw_action[:497] + "..."
        params = ResolutionCreate(
            turn_id=turn_uuid,
            scene_id=state.scene_id,
            story_id=state.story_id,
            actor_id=actor_uuid,
            action=raw_action,
            action_type=ActionType(
                map_action_type(
                    str(state.resolution.get("action_type") or ""),
                    str(state.resolution.get("intent_type") or ""),
                    state.user_input or "",
                )
            ),
            resolution_type=_safe_resolution_type(
                resolution_type,
                bool(state.resolution.get("forced_narrative")),
            ),
            mechanics=mechanics,
            success_level=_safe_success_level(state.resolution.get("success_level")),  # type: ignore[arg-type]
            margin=(
                int(state.resolution.get("roll_total") or 0) - int(state.resolution.get("difficulty_class") or 0)
                if state.resolution.get("roll_total") is not None
                and state.resolution.get("difficulty_class") is not None
                else None
            ),
            effects=effects,
            description=(state.narrative_text or "")[:1000] or None,
            gm_notes=(state.resolution.get("risk_preview") or "")[:1000] or None,
            forced_narrative=bool(state.resolution.get("forced_narrative")),
        )
    except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _safe_success_level)
        logger.warning(
            "Resolution payload validation failed for scene %s turn %s",
            state.scene_id,
            state.turn_id,
            exc_info=True,
        )
        return {}

    try:
        created = await run_sync_read(mongodb_create_resolution, params)  # type: ignore[var-annotated]
    except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _safe_success_level)
        logger.warning(
            "Resolution creation failed for scene %s turn %s",
            state.scene_id,
            state.turn_id,
            exc_info=True,
        )
        return {}

    resolution_id = str(created.id)

    try:
        persist_turn_id = (
            state.turn_id if isinstance(state.turn_id, UUID) else UUID(str(state.turn_id)) if state.turn_id else None
        )
        persistence_payload = await PersistenceService.persist_working_state(
            scene_id=state.scene_id,
            story_id=state.story_id,
            actor_id=state.actor_id,
            entity_context=state.entity_context,
            game_context=state.game_context,
            resolution=state.resolution,
            user_input=state.user_input,
            narrative_text=state.narrative_text,
            turn_id=persist_turn_id,
            pending_proposals=state.pending_proposals,
            resource_deltas=state.resource_deltas
            + _extract_combat_resource_deltas(state.combat_result or {}, state.entity_context),
            memories_to_persist=state.memories_to_persist,
            actor_context=state.actor_context,
            universe_id=state.universe_id,
        )
    except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _safe_success_level)
        logger.warning(
            "Working-state persistence failed for scene %s turn %s",
            state.scene_id,
            state.turn_id,
            exc_info=True,
        )
        persistence_payload = {}

    checkpoint = persistence_payload.get("scene_checkpoint") or {}

    try:
        turn_uuid = (
            state.turn_id  # type: ignore[assignment]
            if isinstance(state.turn_id, UUID)
            else UUID(str(state.turn_id))
            if state.turn_id
            else None
        )
        if turn_uuid and resolution_id:
            await run_sync_read(
                mongodb_update_turn_resolution,
                state.scene_id,
                turn_uuid,
                UUID(resolution_id),
                summary=checkpoint.get("summary") if checkpoint else None,
                checkpoint=checkpoint if checkpoint else None,
            )
    except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _safe_success_level)
        logger.warning(
            "Scene turn update failed after creating resolution %s",
            resolution_id,
            exc_info=True,
        )

    new_state_proposals = list(persistence_payload.get("pending_proposals", []))
    merged_payload = dict(persistence_payload)
    merged_payload["pending_proposals"] = state.pending_proposals + new_state_proposals
    if state.combat_result:
        merged_payload["resource_deltas"] = state.resource_deltas + _extract_combat_resource_deltas(
            state.combat_result, state.entity_context
        )
    if persistence_payload and state.memories_to_persist:
        merged_payload["memories_to_persist"] = []
    return {
        "resolution_id": resolution_id,
        **merged_payload,
    }


async def canonize_checkpoint(state: SceneState) -> dict[str, Any]:
    """
    S6 / FINALIZE: CanonKeeper evaluates pending proposals.

    Writes: accepted proposals to Neo4j (via CanonKeeper → MCP tool).
    Clears pending_proposals after evaluation.
    """
    if not state.pending_proposals:
        return {}

    factory = get_agent_factory()
    ck = factory.create_canonkeeper()
    await ck.evaluate_proposals(
        scene_id=state.scene_id,
        proposals=state.pending_proposals,
    )
    # Improvised NPC bootstrap: seed minimal NPCProfiles for new CHARACTER
    # entities so they show up in the NPC STATE block next turn. Best-effort.
    try:
        seeded = await seed_npc_profiles_for_accepted_proposals(
            state.pending_proposals,
            universe_id=state.universe_id,
            scene_id=state.scene_id,
            story_id=state.story_id,
        )
        if seeded:
            logger.debug("canonize_checkpoint: seeded %d NPC profiles", seeded)
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in canonize_checkpoint)
        logger.warning("canonize_checkpoint: NPC profile seeding failed: %s", exc)
    PersistenceService.clear_scene_runtime_cache(state.scene_id, include_entities=True)
    return {"pending_proposals": []}


async def persist_memories_node(state: SceneState) -> dict[str, Any]:
    """
    Persist extracted memories to MongoDB via mongodb_create_memory.

    Called after extract_memories populates state.memories_to_persist.

    Phase 4 (Tasks 6, 8): each memory entry carries its owner ``entity_id``,
    its ``universe_id``, and the ``witnesses`` cast list — so every present
    character is persisted under its own id (not only the speaker) and the
    who-knows-what filter can rely on the witness record.

    Every memory also carries the scene's in-world ``time_ref`` (Phase 3
    Task 6): the entry's own ``time_ref`` when it has one, else
    ``state.time_ref`` — stored as ``metadata["time_ref"]``, the same shape
    ``PersistenceService.persist_memories`` writes.
    """
    if not state.memories_to_persist:
        return {}

    from monitor_data.tools.mongodb_tools import mongodb_create_memory

    import anyio

    persisted = 0
    failed: list[dict[str, Any]] = []
    attempted = 0
    for entry in state.memories_to_persist:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            # No text, no memory — malformed extractor output is dropped.
            logger.warning("persist_memories_node: dropping memory entry without text")
            continue
        attempted += 1
        owner_raw = entry.get("entity_id") or state.actor_id
        if not owner_raw:
            logger.warning("persist_memories_node: memory without owner (no entity_id, no actor_id)")
            failed.append(entry)
            continue
        universe_raw = entry.get("universe_id") or state.universe_id
        if not universe_raw:
            logger.warning("persist_memories_node: memory without universe_id; skipping")
            failed.append(entry)
            continue
        try:
            owner_id = UUID(str(owner_raw))
            universe_id = UUID(str(universe_raw))
            witness_ids = [str(w) for w in (entry.get("witnesses") or []) if str(w).strip()]
            params = _memory_create(
                state,
                entry,
                owner_id=owner_id,
                universe_id=universe_id,
                witness_ids=witness_ids,
            )
            await anyio.to_thread.run_sync(mongodb_create_memory, params)
            persisted += 1
        except Exception as e:  # noqa: BLE001  # reason: boundary records and continues per memory (in persist_memories_node)
            logger.warning("Failed to persist memory for %s: %s", owner_raw, e)
            failed.append(entry)
            category = (
                RoleplayErrorCategory.MEMORY_PERSIST_NOT_FOUND
                if isinstance(e, ValueError)
                else RoleplayErrorCategory.UNKNOWN
            )
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.SCENE_LOOP,
                category=category,
                message=str(e),
                fatal=False,
                universe_id=state.universe_id,
                story_id=state.story_id,
                scene_id=state.scene_id,
                entity_id=state.actor_id,
            )

    if not attempted:
        # Nothing had a body to persist (garbage entries only) — leave the
        # channel untouched, matching the pre-Phase-4 skip contract.
        return {}
    logger.debug("persist_memories_node: persisted %d memories, %d failed", persisted, len(failed))
    # Failed entries stay in state for the scene-end belt-and-suspenders
    # persist; succeeded ones are cleared so they are never written twice.
    return {"memories_to_persist": failed}


async def complete_current_scene(state: SceneState) -> dict[str, Any]:
    """
    GAP-E: Scene end choreography.

    Called when scene_complete=True. Handles:
    1. Persist any remaining memories (belt-and-suspenders, should already be done)
    1b. One scene summary memory per cast member who never acted in the
       scene (join Task 2) — GM-controlled NPCs present and user characters
       that never spoke
    2. Advance story state (scenes_completed++, in_game_time)
    3. Stamp the scene's in-game time on the proposals, so every fact and
       event canonized from them carries the time it happened at
    4. Check a flashback scene against the canon's chronology
    5. Signal scene ending (CanonKeeper.end_scene placeholder)

    Both scene-end paths reach this node: the automatic path (the routing
    after a turn completes the scene) and the explicit end-scene path
    (``SceneLoop.finalize``). Failures in the memory pass are recorded
    (RoleplayErrorRecorder) and never block the scene transition.
    """
    from datetime import timedelta

    updates: dict[str, Any] = {"scene_complete": True}

    # The scene's in-world time: what it happened at, for everything the
    # scene writes.
    scene_time: datetime | None = state.time_ref
    if state.story_state and scene_time is None:
        scene_time = state.story_state.known_time

    # 1. Persist any remaining memories (belt-and-suspenders)
    if state.memories_to_persist and state.actor_id:
        from monitor_agents.services.persistence_service import PersistenceService

        try:
            memories = [
                {**memory, "time_ref": scene_time} if scene_time is not None and isinstance(memory, dict) else memory
                for memory in state.memories_to_persist
            ]
            await PersistenceService.persist_memories(
                entity_id=state.actor_id,
                scene_id=state.scene_id,
                story_id=state.story_id,
                universe_id=state.universe_id,  # type: ignore[arg-type]
                memories=memories,
            )
            updates["memories_to_persist"] = []
        except Exception as e:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in complete_current_scene)
            logger.warning("Failed to persist memories in complete_current_scene: %s", e)

    # 1b. Scene-end memory pass (join Task 2): the cast members who never
    # acted in this scene — GM-controlled NPCs present and user characters
    # that never spoke — get one summary memory of the scene each, from
    # their own point of view, under their own entity id. The acting
    # character's memories were already extracted per turn.
    from monitor_agents.cast import cast_from_state

    scene_cast = cast_from_state(state)
    acted = {str(a) for a in (state.scene_actors or [])}
    non_actors = [m for m in scene_cast.members if m.entity_id not in acted]
    if non_actors:
        scene_memories: dict[str, Any] = {}
        try:
            extractor = get_agent_factory().create_extractor()
            scene_memories = await extractor.extract_scene_memories(
                transcript=_scene_transcript(state),
                cast=[m.model_dump(mode="json") for m in scene_cast.members],
                scene_id=state.scene_id,
                story_id=state.story_id,
                universe_id=state.universe_id,
                extract_for_ids=[m.entity_id for m in non_actors],
            )
        except Exception as e:  # noqa: BLE001  # reason: recorded below, the scene transition proceeds (in complete_current_scene)
            logger.warning("Scene-end memory extraction failed (non-fatal): %s", e)
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.SCENE_LOOP,
                category=RoleplayErrorCategory.UNKNOWN,
                message=f"scene_end_memory_extraction_failed: {e}",
                fatal=False,
                universe_id=getattr(state, "universe_id", None),
                story_id=state.story_id,
                scene_id=state.scene_id,
                entity_id=state.actor_id,
            )

        from monitor_data.tools.mongodb_tools import mongodb_create_memory

        for memory in scene_memories.get("memories_to_persist") or []:
            if not isinstance(memory, dict) or not str(memory.get("text") or "").strip():
                continue
            entry = dict(memory)
            if scene_time is not None:
                entry.setdefault("time_ref", scene_time)
            owner_raw = entry.get("entity_id")
            universe_raw = entry.get("universe_id") or state.universe_id
            if not owner_raw or not universe_raw:
                logger.warning("scene-end memory without owner or universe; skipping")
                continue
            witness_ids = [str(w) for w in (entry.get("witnesses") or []) if str(w).strip()]
            try:
                params = _memory_create(
                    state,
                    entry,
                    owner_id=UUID(str(owner_raw)),
                    universe_id=UUID(str(universe_raw)),
                    witness_ids=witness_ids,
                )
                await anyio.to_thread.run_sync(mongodb_create_memory, params)
            except Exception as e:  # noqa: BLE001  # reason: recorded below, the remaining entries still persist (in complete_current_scene)
                logger.warning("Scene-end memory persist failed (non-fatal): %s", e)
                await RoleplayErrorRecorder.record(
                    source=RoleplayErrorSource.SCENE_LOOP,
                    category=RoleplayErrorCategory.MEMORY_PERSIST_NOT_FOUND
                    if isinstance(e, ValueError)
                    else RoleplayErrorCategory.UNKNOWN,
                    message=f"scene_end_memory_persist_failed: {e}",
                    fatal=False,
                    universe_id=getattr(state, "universe_id", None),
                    story_id=state.story_id,
                    scene_id=state.scene_id,
                    entity_id=state.actor_id,
                )

    # 2. Advance story state
    if state.story_state:
        current_time = state.story_state.in_game_time
        new_time = current_time + timedelta(minutes=state.total_minutes_passed)
        updates["story_state"] = {
            **state.story_state.model_dump(),
            "in_game_time": new_time,
            "scenes_completed": state.story_state.scenes_completed + 1,
        }
        if scene_time is None and state.story_state.known_time is not None:
            scene_time = new_time

    # 3. Stamp the scene's in-game time on the proposals. CanonKeeper writes
    # every fact and event canonized from them with this time_ref, so what
    # the world learned in this scene is dated in the world's own clock.
    if state.pending_proposals and scene_time is not None:
        updates["pending_proposals"] = [_stamp_time_ref(proposal, scene_time) for proposal in state.pending_proposals]

    # 4. A flashback is checked against the canon's chronology before it is
    # canonized; its warnings are surfaced with the scene.
    if _is_flashback(state.temporal_mode):
        warnings = await _validate_flashback(state, scene_time=scene_time)
        if warnings:
            updates["temporal_warnings"] = warnings
            logger.warning(
                "Flashback scene %s has %d temporal warning(s)",
                state.scene_id,
                len(warnings),
            )

    # 5. Scene-end bookkeeping via CanonKeeper.end_scene()
    # Best-effort: failure here must not block scene completion.
    try:
        ck = get_agent_factory().create_canonkeeper()
        await ck.end_scene(
            scene_id=state.scene_id,
            story_id=state.story_id,
            actor_id=state.actor_id,
            universe_id=getattr(state, "universe_id", None),
        )
    except Exception as e:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in complete_current_scene)
        logger.warning("CanonKeeper.end_scene failed (non-fatal): %s", e)
        await RoleplayErrorRecorder.record(
            source=RoleplayErrorSource.CANONKEEPER,
            category=RoleplayErrorCategory.CANONKEEPER_WRITE_FAILED,
            message=str(e),
            fatal=False,
            universe_id=getattr(state, "universe_id", None),
            story_id=state.story_id,
            scene_id=state.scene_id,
            entity_id=state.actor_id,
        )

    # 6. Downtime trigger (P-21): when the story arc reaches "resolution",
    # signal that progression options are available.
    story_state_dict = updates.get("story_state") or {}
    arc_label = story_state_dict.get("arc_label") or (state.story_state.arc_label if state.story_state else None)
    if arc_label == "resolution":
        updates["downtime_available"] = True
        logger.info("Downtime available: story arc reached 'resolution'")

    logger.info(
        "Completing scene %s (story %s, scenes_completed now %s, in_game_time advanced by %d min)",
        state.scene_id,
        state.story_id,
        updates.get("story_state", {}).get("scenes_completed", "?"),
        state.total_minutes_passed,
    )

    return updates


# =============================================================================
# Narrative coherence nodes (extract_facts + check_consistency)
# =============================================================================


async def extract_facts(state: SceneState) -> dict[str, Any]:
    """
    Extract concrete facts from narration for continuity tracking.
    """
    factory = get_agent_factory()
    agent = factory.create_extractor()
    return await agent.extract_facts(
        narrative_text=state.narrative_text,
        established_facts=state.established_facts,
        scene_id=state.scene_id,
    )


async def check_consistency(state: SceneState) -> dict[str, Any]:
    """
    Lightweight consistency check against established facts.
    """
    factory = get_agent_factory()
    agent = factory.create_world_rules()
    return await agent.check_consistency(
        narrative_text=state.narrative_text,
        established_facts=state.established_facts,
        turn_context=state.turn_context,
        source_profile=state.source_profile,
        scene_id=state.scene_id,
    )


async def check_events(state: SceneState) -> dict[str, Any]:
    """
    FASE ALTO (Item 1): ResourceEngine — detect spends, apply earns, fire thresholds.
    """
    factory = get_agent_factory()
    agent = factory.create_world_rules()
    return await agent.check_events(
        game_context=state.game_context,
        working_state=state.working_state,
        user_input=state.user_input,
        turns_count=state.turns_count,
        scene_complete=state.scene_complete,
        resolution=state.resolution,
    )


async def check_foreshadowing(state: SceneState) -> dict[str, Any]:
    """Propose 0-2 plants and 0-2 payoffs for this turn; persist open plants.

    Best-effort: any failure here is logged and swallowed (the scene continues).
    """
    from monitor_agents.foreshadowing.agent import ForeshadowingAgent
    from monitor_data.schemas.foreshadowing import ForeshadowingCreate
    from monitor_data.tools.mongodb_tools import (
        mongodb_create_foreshadowing,
        mongodb_mark_foreshadowing_paid,
    )
    import anyio

    try:
        agent = ForeshadowingAgent()
        proposals = await agent.propose(
            scene_id=state.scene_id,
            story_id=state.story_id,
            narrative_text=state.narrative_text or "",
            entities=state.entity_context,
            player_action=state.user_input or "",
        )
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in check_foreshadowing)
        logger.warning("check_foreshadowing: agent failed: %s", exc)
        return {"foreshadowing_planted": 0, "foreshadowing_paid": 0}

    planted = 0
    for plant in proposals.get("plants", []):
        try:
            await anyio.to_thread.run_sync(
                mongodb_create_foreshadowing,
                ForeshadowingCreate(
                    scene_id=state.scene_id,
                    story_id=state.story_id,
                    kind="plant",
                    summary=str(plant.get("summary") or "")[:200],
                    planted_by_turn=state.turns_count,
                    target_turn=int(plant.get("target_turn") or state.turns_count + 5),
                ),
            )
            planted += 1
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in check_foreshadowing)
            logger.debug("check_foreshadowing: plant write failed: %s", exc)

    open_items = state.scene_foreshadowing_open or []
    open_by_summary = {str(o.get("summary") or "").strip().lower(): o for o in open_items if isinstance(o, dict)}
    paid = 0
    for payoff in proposals.get("payoffs", []):
        summary = str(payoff.get("summary") or "").strip()
        if not summary:
            continue
        match = open_by_summary.get(summary.lower())
        if not match:
            continue
        try:
            await anyio.to_thread.run_sync(
                lambda fid, turn: mongodb_mark_foreshadowing_paid(fid, paid_at_turn=turn),
                UUID(str(match.get("foreshadowing_id"))),
                state.turns_count,
            )
            paid += 1
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in check_foreshadowing)
            logger.debug("check_foreshadowing: payoff write failed: %s", exc)

    return {"foreshadowing_planted": planted, "foreshadowing_paid": paid}


async def _lookup_entity_by_name_and_universe(name: str, universe_id: UUID | None) -> dict[str, Any] | None:
    """Find a Neo4j entity by (name, universe_id). Returns the entity dict or None.

    Best-effort: any failure is swallowed and returns None (the caller skips
    NPCProfile creation rather than breaking the canonize step).
    """
    if not name:
        return None
    try:
        from monitor_agents.utils.db_readers import run_sync_read
        from monitor_data.db.neo4j import get_neo4j_client

        client = get_neo4j_client()
        cypher = (
            "MATCH (e:Entity) WHERE toLower(e.name) = toLower($name) "
            "AND ($uid IS NULL OR e.universe_id = $uid) "
            "RETURN e {.*} AS e LIMIT 1"
        )
        rows: list = await run_sync_read(
            client.execute_read,
            cypher,
            {"name": name, "uid": str(universe_id) if universe_id else None},
        )
        if not rows:
            return None
        row = rows[0]
        if not isinstance(row, dict):
            return None
        return row.get("e")
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _lookup_entity_by_name_and_universe)
        logger.debug("_lookup_entity_by_name_and_universe: %s", exc)
        return None


async def seed_npc_profiles_for_accepted_proposals(
    proposals: list[dict[str, Any]],
    *,
    universe_id: UUID | None,
    scene_id: UUID,
    story_id: UUID,
) -> int:
    """For each CHARACTER entity proposal, look up the entity in Neo4j and
    create a minimal NPCProfile (current_emotional_state='neutral', gm_notes
    from the proposal description). Returns the number seeded. Never raises.
    """
    if not proposals:
        return 0
    try:
        from monitor_data.schemas.npc_profiles import NPCProfileCreate
        from monitor_data.tools.mongodb_tools import mongodb_create_npc_profile
        import anyio
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in seed_npc_profiles_for_accepted_proposals)
        logger.debug("seed_npc_profiles: imports failed: %s", exc)
        return 0

    seeded = 0
    for proposal in proposals:
        if not isinstance(proposal, dict):
            continue
        if proposal.get("proposal_type") != "ENTITY":
            continue
        content = proposal.get("content") or {}
        if not isinstance(content, dict):
            continue
        if (content.get("entity_type") or "").upper() != "CHARACTER":
            continue
        name = str(content.get("name") or "").strip()
        if not name:
            continue
        try:
            entity = await _lookup_entity_by_name_and_universe(name, universe_id)
            if not entity:
                continue
            eid = entity.get("id") or entity.get("entity_id")
            if not eid:
                continue
            description = str(content.get("description") or "").strip()
            gm_notes = description[:1000] if description else None
            params = NPCProfileCreate(
                entity_id=UUID(str(eid)),
                universe_id=universe_id,
                traits={},
                values=[],
                fears=[],
                desires=[],
                speech_style=None,
                catchphrases=[],
                mannerisms=[],
                emotional_tendencies=[],
                preferences=[],
                triggers=[],
                secrets=[],
                gm_notes=gm_notes,
                current_emotional_state="neutral",
                relationship_states={},
                relationship_states_by_universe={},
                current_emotional_state_by_universe={},
            )
            await anyio.to_thread.run_sync(mongodb_create_npc_profile, params)
            seeded += 1
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in seed_npc_profiles_for_accepted_proposals)
            logger.debug("seed_npc_profiles: failed for %r: %s", name, exc)
    return seeded


def _chat_tail(chat_log: Any, *, limit: int = 6) -> list[dict[str, str]]:
    """Last `limit` chat messages as {role, mode, content} dicts (IC/OOC labeled)."""
    if not isinstance(chat_log, list) or not chat_log:
        return []
    tail: list[dict[str, str]] = []
    for m in chat_log[-limit:]:
        if not isinstance(m, dict):
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue
        meta: dict[str, Any] = {}
        metadata = m.get("metadata")
        if isinstance(metadata, dict):
            meta = metadata
        mode = str(m.get("chat_mode") or meta.get("chat_mode") or "ic")
        tail.append({"role": str(m.get("role") or "?"), "mode": mode, "content": content})
    return tail


def route_after_narration(state: SceneState) -> str:
    """
    Decide whether to loop for another turn or end the scene.

    Routing logic:
    - scene_complete flag  → complete_current_scene → canonize → end
    - turns_count >= max   → complete_current_scene → canonize → end (safety)
    - otherwise            → back to await_user (not shown in graph; user input
                             is injected externally between invocations)
    """
    if state.scene_complete or state.turns_count >= state.max_turns:
        return "complete_current_scene"
    return END


def route_after_resolve(state: SceneState) -> str:
    """Route after resolve based on resolution type."""
    if state.scene_complete and not state.user_input:
        return "complete_current_scene"  # finalize(): there is no turn to narrate

    if not state.resolution:
        return "narrate"

    res_type = state.resolution.get("resolution_type")
    if res_type == "forced_narrative_pushback":
        return END  # Wait for user choice

    return "narrate"


# =============================================================================
# GRAPH CONSTRUCTION
# =============================================================================


def build_scene_graph() -> StateGraph:
    """
    Build and compile the Scene Loop StateGraph.

    Nodes follow the CONVERSATIONAL_LOOPS.md S1→S6 flow.
    Checkpointing is configured separately in ``run_scene()``.
    """
    global _SCENE_GRAPH_TEMPLATE
    if _SCENE_GRAPH_TEMPLATE is not None:
        return _SCENE_GRAPH_TEMPLATE

    graph = StateGraph(SceneState)

    graph.add_node("load_context", load_context)
    graph.add_node("resolve", resolve_action)
    graph.add_node("run_combat", run_combat_node)
    graph.add_node("narrate", narrate)
    graph.add_node("extract_new_entities", extract_new_entities)
    graph.add_node("extract_memories", extract_memories)
    graph.add_node("extract_facts", extract_facts)
    graph.add_node("persist_memories", persist_memories_node)
    graph.add_node("check_consistency", check_consistency)
    graph.add_node("check_events", check_events)
    graph.add_node("check_foreshadowing", check_foreshadowing)
    graph.add_node("persist_turn_artifacts", persist_turn_artifacts)
    graph.add_node("complete_current_scene", complete_current_scene)
    graph.add_node("canonize", canonize_checkpoint)

    # Entry
    graph.set_entry_point("load_context")

    # Edges
    # A finalization request closes the scene straight away — no resolve, no
    # narration of an empty turn.
    graph.add_conditional_edges(
        "load_context",
        lambda state: "complete_current_scene" if state.finalize_requested else "resolve",
        {"complete_current_scene": "complete_current_scene", "resolve": "resolve"},
    )
    graph.add_conditional_edges(
        "resolve",
        route_after_resolve,
        {"narrate": "run_combat", "complete_current_scene": "complete_current_scene", END: END},
    )
    graph.add_edge("run_combat", "narrate")
    # Fan out: three extractors run concurrently after narrate.
    graph.add_edge("narrate", "extract_new_entities")
    graph.add_edge("narrate", "extract_memories")
    graph.add_edge("narrate", "extract_facts")
    # Fan in: wait for ALL extractors before persisting.
    graph.add_edge("extract_new_entities", "persist_memories")
    graph.add_edge("extract_memories", "persist_memories")
    graph.add_edge("extract_facts", "persist_memories")
    graph.add_edge("persist_memories", "check_consistency")
    graph.add_edge("persist_memories", "check_events")
    graph.add_edge("check_consistency", "persist_turn_artifacts")
    graph.add_edge("check_events", "persist_turn_artifacts")
    # Foreshadowing fires in parallel with consistency/events; its plants/payoffs
    # are persisted straight to MongoDB, no need to fan into persist_turn_artifacts.
    graph.add_edge("persist_memories", "check_foreshadowing")
    graph.add_conditional_edges(
        "persist_turn_artifacts",
        route_after_narration,
        {"complete_current_scene": "complete_current_scene", "canonize": "canonize", END: END},
    )
    graph.add_edge("complete_current_scene", "canonize")
    graph.add_edge("canonize", END)

    _SCENE_GRAPH_TEMPLATE = graph
    return _SCENE_GRAPH_TEMPLATE


# =============================================================================
# PUBLIC API
# =============================================================================


class SceneLoop:
    """
    Manages a single scene from start to canonization.

    Acquires a MongoDBSaver checkpointer so loop state survives restarts.
    """

    # ------------------------------------------------------------------
    # Data Layer Helpers (Bridge for CLI)
    # ------------------------------------------------------------------

    @staticmethod
    def get_gm_profile(profile_id: UUID) -> dict[str, Any] | None:
        """Fetch a GM profile from the data layer."""
        from monitor_data.tools.mongodb_tools import mongodb_get_gm_profile

        profile = mongodb_get_gm_profile(profile_id)
        return profile.model_dump() if profile else None

    def __init__(
        self,
        scene_id: UUID,
        story_id: UUID,
        universe_id: UUID | None = None,
        gm_profile_id: UUID | None = None,
        gm_profile: dict[str, Any] | None = None,
        max_turns: int = 50,
        play_mode: str = "dice_game_system",
        system_id: str | None = None,
        pack_id: str | None = None,
        system_source_type: str | None = None,
        system_source_id: str | None = None,
        actor_id: UUID | None = None,
        actor_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        roll_mode: str = "normal",
        tension_score: float = 0.5,
        story_state: dict[str, Any] | None = None,
        agreements_lines: list[str] | None = None,
        agreements_veils: list[str] | None = None,
        director_notes: list[str] | None = None,
        ooc_exchanges: list[dict[str, Any]] | None = None,
        chat_log: list[Any] | None = None,
        opening_recap: str = "",
        cast: Cast | None = None,
        owner_id: str | UUID | None = None,
    ) -> None:
        self.scene_id = scene_id
        self.story_id = story_id
        self.universe_id = universe_id
        self.gm_profile_id = gm_profile_id
        self.gm_profile = gm_profile
        self.max_turns = max_turns
        self.play_mode = play_mode
        self.system_id = system_id
        self.pack_id = pack_id
        self.system_source_type = system_source_type
        self.system_source_id = system_source_id
        self.actor_id = actor_id
        self.actor_context = actor_context
        self.session_tone = session_tone
        self.roll_mode = roll_mode
        self.tension_score = tension_score
        self.story_state = story_state
        self.agreements_lines = list(agreements_lines or [])
        self.agreements_veils = list(agreements_veils or [])
        # Player-established facts asserted OOC ("this happens in Santiago").
        # Kept as a REFERENCE to the session's list so notes recorded after
        # this loop was cached still show up on the next turn.
        self.director_notes = director_notes if director_notes is not None else []
        # OOC Q&A exchanges — REFERENCE to the session's list (same pattern
        # as director_notes) so answers given mid-scene show up next turn.
        self.ooc_exchanges = ooc_exchanges if ooc_exchanges is not None else []
        # Live chat-log reference (last 6 messages are derived per-turn via
        # _chat_tail); refresh on every get_scene_loop call.
        self.chat_log = chat_log
        # Optional one-line recap from the previous scene (Task 7).
        self.opening_recap = opening_recap
        # The scene cast (who is who). Refreshed by the caller on every turn,
        # so a mid-scene speaker switch is picked up on the next turn.
        self.cast = cast
        # The acting owner (multi-tenancy). Bound to the owner context around
        # every turn so write-tool ownership assertions and usage accounting
        # see it even when the loop runs outside an authenticated request.
        self.owner_id = str(owner_id) if owner_id is not None else None
        # Task 9 (fix round 1): register an empty history so narrate can
        # append suggestions across calls within this process. The list is a
        # single shared object reference — narrate mutates it.
        _IMAGE_SUGGESTION_HISTORY.setdefault(scene_id, [])
        self._graph = build_scene_graph()

    @owner_scoped
    async def run(
        self,
        user_input: str,
        resolution_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Execute one full turn of the scene loop.

        Args:
            user_input: The player's action or speech for this turn.

        Returns:
            The updated scene state as a dict (includes narrative_text).
        """
        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = str(self.scene_id)
            config = {"configurable": {"thread_id": thread_id}}

            initial = SceneState(
                scene_id=self.scene_id,
                story_id=self.story_id,
                universe_id=getattr(self, "universe_id", None),
                owner_id=getattr(self, "owner_id", None),
                gm_profile_id=getattr(self, "gm_profile_id", None),
                user_input=user_input,
                max_turns=self.max_turns,
                play_mode=getattr(self, "play_mode", "dice_game_system"),
                system_id=getattr(self, "system_id", None),
                pack_id=getattr(self, "pack_id", None),
                system_source_type=getattr(self, "system_source_type", None),
                system_source_id=getattr(self, "system_source_id", None),
                actor_id=getattr(self, "actor_id", None),
                actor_context=getattr(self, "actor_context", None),
                session_tone=getattr(self, "session_tone", "dramatic"),
                tension_score=getattr(self, "tension_score", 0.5),
                roll_mode=getattr(self, "roll_mode", "normal"),
                story_state=getattr(self, "story_state", None),
                agreements_lines=getattr(self, "agreements_lines", []),
                agreements_veils=getattr(self, "agreements_veils", []),
                # The GMAgent and Narrator treat these as established truth
                # instead of improvising settings.
                director_notes=list(getattr(self, "director_notes", []) or []),
                ooc_exchanges=list(getattr(self, "ooc_exchanges", []) or []),
                recent_chat=_chat_tail(getattr(self, "chat_log", None)),
                opening_recap=str(getattr(self, "opening_recap", "") or ""),
                cast=getattr(self, "cast", None),
                resolution=resolution_override,
            )
            # Add pre-loaded gm_profile to state if available
            gm_profile = getattr(self, "gm_profile", None)
            if gm_profile:
                initial.gm_profile = gm_profile

            turn_started = time.perf_counter()
            result = await compiled.ainvoke(initial.model_dump(exclude=set(_CARRIED_CHANNELS)), config=config)
            result["turn_latency_ms"] = _record_turn_latency(self.scene_id, time.perf_counter() - turn_started)

            # Reaching max_turns ends the scene too; tell the caller so it can move on.
            if result.get("turns_count", 0) >= self.max_turns:
                result["scene_complete"] = True

            return result

    @owner_scoped
    async def finalize(self) -> None:
        """
        Force scene completion (e.g. player quits mid-scene).

        Triggers canonization of all pending proposals.
        """
        # Task 9 (fix round 1): release the in-memory suggestion history
        # associated with this scene so the registry doesn't grow unbounded
        # across many scenes.
        _IMAGE_SUGGESTION_HISTORY.pop(self.scene_id, None)
        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = str(self.scene_id)
            config = {"configurable": {"thread_id": thread_id}}

            await compiled.ainvoke(
                {
                    "scene_id": self.scene_id,
                    "story_id": self.story_id,
                    "scene_complete": True,
                    "finalize_requested": True,
                    "user_input": None,
                    "memories_to_persist": [],
                    "max_turns": self.max_turns,
                    "system_id": getattr(self, "system_id", None),
                    "pack_id": getattr(self, "pack_id", None),
                    "system_source_type": getattr(self, "system_source_type", None),
                    "system_source_id": getattr(self, "system_source_id", None),
                },
                config=config,
            )

    async def backtrack(self) -> dict[str, Any]:
        """
        Undo the last turn by reverting to the state before the last user input.

        Returns:
            The restored scene state.
        """
        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = str(self.scene_id)
            config = {"configurable": {"thread_id": thread_id}}

            # Get history (most recent snapshot first).
            history = [state async for state in compiled.aget_state_history(config)]  # type: ignore[arg-type]

            if len(history) < 2:
                return {"error": "Cannot backtrack further."}

            current_values = dict(history[0].values or {})
            current_turns = int(current_values.get("turns_count") or 0)
            if current_turns <= 0:
                return {"error": "Cannot backtrack further."}

            # Find the terminal checkpoint (next == ()) of the previous completed turn.
            # Checking turns_count < current_turns ensures repeated backtrack() calls
            # step backward turn-by-turn even though each backtrack() appends a snapshot.
            prev_turn_state = next(
                (
                    snap
                    for snap in history[1:]
                    if not snap.next and int((snap.values or {}).get("turns_count") or 0) < current_turns
                ),
                None,
            )

            base_defaults: dict[str, Any] = {
                "turns_count": 0,
                "durable_turn_count": 0,
                "total_minutes_passed": 0,
                "pending_proposals": [],
                "pending_roll": None,
                "established_facts": [],
                "image_suggestions": [],
                "narrative_text": None,
                "resolution": None,
                "resolution_id": None,
                "turn_id": None,
                "user_input": None,
                "memories_to_persist": [],
                "combat_state": None,
            }

            if prev_turn_state is not None:
                restored_values = {**base_defaults, **dict(prev_turn_state.values or {})}
            else:
                # Undoing Turn 1 restores the pre-turn-1 initial scene state.
                restored_values = {**dict(history[-1].values or {}), **base_defaults}

            # The turn also wrote outside the checkpoint. Undo that first, and only
            # rewind the checkpoint once it worked, so the two never disagree.
            restore_point = prev_turn_state if prev_turn_state is not None else history[-1]
            rewind = await _rewind_scene_writes(self.scene_id, restore_point.created_at, restored_values)
            if "error" in rewind:
                return rewind

            restored_suggestions: list[ImageSuggestion] = []
            for item in restored_values.get("image_suggestions") or []:
                if isinstance(item, ImageSuggestion):
                    restored_suggestions.append(item)
                elif isinstance(item, dict):
                    with contextlib.suppress(Exception):
                        restored_suggestions.append(ImageSuggestion.model_validate(item))
            _IMAGE_SUGGESTION_HISTORY[self.scene_id] = restored_suggestions

            await compiled.aupdate_state(
                config,  # type: ignore[arg-type]
                restored_values,
            )
            PersistenceService.clear_scene_runtime_cache(self.scene_id)

            return {**restored_values, "undone": rewind}


async def _rewind_scene_writes(
    scene_id: UUID, restore_point: str | None, restored_values: dict[str, Any]
) -> dict[str, Any]:
    """Remove what the scene wrote after the restore point; P-7.

    Returns what was undone, or ``{"error": ...}``. A refusal changes nothing. A database
    failure can leave the rewind part done, and running it again finishes it, since it
    deletes by the same boundary.
    """
    import anyio
    from monitor_data.schemas.vectors import VectorDeleteRequest
    from monitor_data.tools.mongodb_tools.scene_rewind import SceneRewindRefused, mongodb_rewind_scene
    from monitor_data.tools.qdrant_tools import qdrant_delete

    if not restore_point:
        return {"error": "Cannot backtrack: the checkpoint has no time, so its later writes can't be found."}
    since = datetime.fromisoformat(restore_point)
    earlier: dict[str, dict[str, Any]] = {}
    snapshot = restored_values.get("working_state")
    if isinstance(snapshot, dict) and snapshot.get("state_id"):
        earlier[str(snapshot["state_id"])] = snapshot
    try:
        result = await anyio.to_thread.run_sync(
            functools.partial(mongodb_rewind_scene, scene_id, since, working_states=earlier)
        )
    except SceneRewindRefused as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001  # reason: reported to the player; the checkpoint stays put and a retry finishes the job
        logger.warning("backtrack: rewinding scene %s failed: %s", scene_id, exc)
        return {
            "error": (
                "The turn may be partly undone: the database stopped responding. "
                "Run /backtrack again to finish; it picks up where this stopped."
            )
        }
    for memory_id in result.memory_ids_removed:
        try:
            await anyio.to_thread.run_sync(
                qdrant_delete, VectorDeleteRequest(collection="memories", id=UUID(memory_id))
            )
        except Exception as exc:  # noqa: BLE001  # reason: the memory is gone from MongoDB; a stale vector is reported, not fatal
            logger.warning("backtrack: memory vector %s not deleted: %s", memory_id, exc)
            result.not_undone.append(f"memory {memory_id}: its search vector is still stored")
    return result.model_dump()


_NON_COMBATANT_ENTITY_TYPES = frozenset(
    {
        "location",
        "place",
        "region",
        "room",
        "object",
        "item",
        "artifact",
        "weapon",
        "armor",
        "vehicle",
        "faction",
        "organization",
        "group",
        "concept",
        "event",
        "lore",
        "rule",
        "document",
    }
)


def _is_combatant_entity(entity: dict[str, Any], *, actor_id: UUID | str | None = None) -> bool:
    """Return True if ``entity`` can participate as a combatant (PC or creature/NPC)."""
    if not isinstance(entity, dict):
        return False
    eid = entity.get("id")
    if not eid:
        return False
    props = entity.get("properties")
    if not isinstance(props, dict):
        props = {}
    if props.get("non_combatant") is True:
        return False
    is_pc = str(props.get("role") or "").upper() == "PC" or (actor_id is not None and str(eid) == str(actor_id))
    if is_pc:
        return True
    etype = str(entity.get("entity_type") or entity.get("type") or props.get("entity_type") or "").strip().lower()
    if etype in _NON_COMBATANT_ENTITY_TYPES:
        return False
    return True


async def _run_combat(
    scene_id: UUID,
    story_id: UUID,
    user_input: str,
    entity_context: list[dict[str, Any]],
    game_context: dict[str, Any],
    source_profile: dict[str, Any],
    gm_profile: dict[str, Any] | None = None,
    session_tone: str = "dramatic",
    prior_combat_state: dict[str, Any] | None = None,
    actor_id: UUID | None = None,
    previous_combat: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """
    Bootstrap or resume a CombatLoop for the current scene.

    Returns combat result dict or None if combat can't be started.
    """
    from monitor_agents.loops.combat_loop import CombatantState, CombatLoop

    narrative_parts: list[str] = []
    prior_combat_state = prior_combat_state or previous_combat

    if isinstance(prior_combat_state, dict) and prior_combat_state.get("combat_active"):
        loop = CombatLoop.from_checkpoint_state(
            prior_combat_state,
            entity_context=entity_context,
            game_context=game_context,
            source_profile=source_profile,
            gm_profile=gm_profile,
            session_tone=session_tone,
        )
        hp_before = {str(c.entity_id): int(c.hp_current) for c in loop.state.combatants}
    else:
        # Build combatants from combat-capable entities only (exclude locations, items, factions, etc.)
        combatants: list[CombatantState] = []
        for entity in entity_context:
            if not _is_combatant_entity(entity, actor_id=actor_id):
                continue
            props = entity.get("properties", {}) if isinstance(entity, dict) else {}
            if not isinstance(props, dict):
                props = {}
            eid = entity.get("id")
            name = entity.get("name") or props.get("name") or str(eid)

            attrs = props.get("attributes", {})
            if not isinstance(attrs, dict):
                attrs = {}

            raw_hp_curr = props.get("hp_current")
            raw_hp = props.get("hp")
            hp = int(raw_hp_curr) if raw_hp_curr is not None else int(raw_hp) if raw_hp is not None else 10
            raw_hp_max = props.get("hp_max")
            hp_max_val = (
                int(raw_hp_max) if raw_hp_max is not None else int(raw_hp) if raw_hp is not None else max(hp, 10)
            )

            is_pc = str(props.get("role") or "").upper() == "PC" or (actor_id is not None and str(eid) == str(actor_id))

            combatants.append(
                CombatantState(
                    entity_id=UUID(str(eid)),
                    name=str(name),
                    initiative=0,
                    is_pc=is_pc,
                    hp_current=hp,
                    hp_max=hp_max_val,
                    attributes={k: int(v) for k, v in attrs.items() if isinstance(v, (int, float))},
                )
            )

        if len(combatants) < 2:
            logger.debug("Combat skipped: need at least 2 combatants, got %d", len(combatants))
            return None

        has_pc = any(c.is_pc for c in combatants)
        has_enemy = any(not c.is_pc for c in combatants)
        if not has_pc or not has_enemy:
            logger.debug("Combat skipped: need PC and enemy, pc=%s enemy=%s", has_pc, has_enemy)
            return None

        hp_before = {str(c.entity_id): int(c.hp_current) for c in combatants}
        loop = CombatLoop(
            scene_id=scene_id,
            story_id=story_id,
            combatants=combatants,
            entity_context=entity_context,
            game_context=game_context,
            source_profile=source_profile,
            gm_profile=gm_profile,
            session_tone=session_tone,
        )

        # Start: roll initiative
        await loop.start()
        # If NPCs rolled higher initiative than the PC, resolve their opening actions first
        # so loop.step(user_input) executes on the PC's actual initiative slot.
        if loop.state.combat_active and not loop.state.awaiting_pc_input:
            opening_npc_narratives = await loop._advance_npc_turns()
            narrative_parts.extend(opening_npc_narratives)

    if loop.state.combat_active:
        result = await loop.step(user_input)
        if result.get("narrative_text"):
            narrative_parts.append(result["narrative_text"])
    else:
        result = loop._snapshot()

    # Bounded async advance if NPC turns remain before the next PC slot (never spin-locks).
    safety_rounds = 0
    while result.get("combat_active") and not result.get("awaiting_pc_input") and safety_rounds < 5:
        safety_rounds += 1
        extra_narratives = await loop._advance_npc_turns()
        narrative_parts.extend(extra_narratives)
        if loop.state.combat_active and not loop.state.awaiting_pc_input:
            loop.state.awaiting_pc_input = True
        result = loop._snapshot()

    combat_log = list(result.get("combat_log", []))
    combatants_out: list[dict[str, Any]] = []
    for entry in result.get("combatants", []):
        copied = dict(entry)
        eid_str = str(copied.get("entity_id") or "")
        if eid_str in hp_before:
            copied["hp_before"] = hp_before[eid_str]
        combatants_out.append(copied)

    # Build final combat summary
    final_narrative = "\n".join(p for p in narrative_parts if p)
    if result.get("combat_active") and result.get("awaiting_pc_input"):
        final_narrative += f"\n\nCombat continues — Round {result.get('round_number', 1)}. Your turn. What do you do?"

    return {
        "narrative_text": final_narrative or "Combat engaged.",
        "combat_active": result.get("combat_active", False),
        "victory_side": result.get("victory_side"),
        "combat_log": combat_log,
        "combatants": combatants_out,
        "round_number": result.get("round_number", 1),
        "awaiting_pc_input": result.get("awaiting_pc_input", True),
        "pending_proposals": list(result.get("pending_proposals") or []),
        "resolution": result.get("resolution"),
        "checkpoint_state": loop.to_checkpoint_state() if result.get("combat_active") else None,
        "combat_state": loop.to_checkpoint_state(),
        "starting_hp": hp_before,
    }


def _extract_combat_resource_deltas(
    combat_result: dict[str, Any],
    entity_context: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract HP/resource deltas from combat result combatants.

    Compares each combatant's post-combat HP to their pre-turn HP (from
    ``combatant["hp_before"]`` when recorded, else ``entity_context`` properties
    with the same 10-HP default ``_run_combat`` uses) and emits resource_delta
    dicts for the PC so that ``persist_working_state`` applies the HP change.

    T-092 carryover: combat damage was computed by CombatLoop.apply_damage
    but never merged back into the scene state's resource_deltas.
    """
    deltas: list[dict[str, Any]] = []
    if not combat_result:
        return deltas

    combatants = combat_result.get("combatants") or []
    if not combatants:
        return deltas

    # Build a lookup of explicit pre-combat HP from entity_context when present
    pre_hp: dict[str, int | None] = {}
    for entity in entity_context:
        eid = str(entity.get("id") or "")
        props = entity.get("properties", {}) if isinstance(entity, dict) else {}
        if not isinstance(props, dict):
            props = {}
        raw_curr = props.get("hp_current")
        raw_hp = props.get("hp")
        if raw_curr is not None:
            pre_hp[eid] = int(raw_curr)
        elif raw_hp is not None:
            pre_hp[eid] = int(raw_hp)
        else:
            pre_hp[eid] = None

    for combatant in combatants:
        eid = str(combatant.get("entity_id") or "")
        is_pc = combatant.get("is_pc", False)
        if not is_pc or not eid:
            continue

        post_hp = int(combatant.get("hp_current") if combatant.get("hp_current") is not None else 0)
        if combatant.get("hp_before") is not None:
            pre_hp_val = int(combatant["hp_before"])
        elif eid in pre_hp:
            explicit_pre = pre_hp[eid]
            pre_hp_val = explicit_pre if explicit_pre is not None else int(combatant.get("hp_max") or 10)
        else:
            continue

        hp_delta = post_hp - pre_hp_val
        if hp_delta == 0:
            continue

        deltas.append(
            {
                "resource_key": "HP",
                "resource_name": "HP",
                "delta": hp_delta,
                "max_value": int(combatant.get("hp_max") or 10),
                "source": "combat",
                "reason": f"Combat damage: HP {pre_hp_val} → {post_hp}",
            }
        )

    return deltas
