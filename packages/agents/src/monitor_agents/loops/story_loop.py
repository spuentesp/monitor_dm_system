"""
Story Loop — LangGraph StateGraph for campaign/arc progression.

LAYER: 2 (agents)
IMPORTS FROM: monitor_data (Layer 1), langgraph, external libs
CALLED BY: main_loop.py (via StoryLoop.run())

Manages scene sequences within a story arc.  Delegates interactive
narrative to SceneLoop, handles scene transitions, and writes the
story-level canonical record (Story node in Neo4j) via CanonKeeper.

Flow: init_story → [scene_loop per scene] → finalize_story
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from langgraph.checkpoint.mongodb import MongoDBSaver
from langgraph.graph import END, StateGraph
from monitor_data.config import settings
from monitor_data.schemas.roleplay_errors import RoleplayErrorCategory, RoleplayErrorSource
from monitor_data.tenancy import owner_scoped
from pydantic import BaseModel, Field

from monitor_agents.agent_factory import get_agent_factory
from monitor_agents.services.roleplay_error_recorder import RoleplayErrorRecorder
from monitor_agents.utils.db_readers import (
    mongodb_create_scene,
    mongodb_create_story_outline,
    mongodb_get_story_outline,
    mongodb_list_scenes,
    run_sync_read,
)

logger = logging.getLogger(__name__)

# The data-layer server reports a refused or failed tool as text.
_TOOL_ERROR_PREFIXES = ("Authorization error:", "Validation error:", "Error executing tool:")


class AgendaTickError(RuntimeError):
    """The NPC agenda tick did not go through."""


# =============================================================================
# STATE SCHEMA
# =============================================================================


class StoryState(BaseModel):
    """State that flows across the Story Loop."""

    story_id: UUID
    universe_id: UUID
    # Acting owner (multi-tenancy), carried on state so nested loops and
    # tool calls can forward it explicitly (monitor_data.tenancy).
    owner_id: str | None = None

    # Temporal tracking
    in_game_time: datetime = Field(
        default_factory=lambda: datetime(1000, 1, 1, 12, 0, tzinfo=UTC),
        description="The current absolute time within the fictional world.",
    )
    in_game_time_source: str | None = Field(
        default=None,
        description=(
            "Where the in-game time came from ('story', 'world_seed', 'model', 'fallback'). "
            "None means the story has not been given a time yet."
        ),
    )
    world_ticks: int = Field(default=0, description="Total number of regional/global simulation steps.")

    @property
    def known_time(self) -> datetime | None:
        """The in-game time, once the story has been given one; the default is no date (DL-14)."""
        return self.in_game_time if self.in_game_time_source is not None else None
    last_scene_duration_minutes: int = Field(default=0, description="Minutes passed in the last scene.")

    # Narrative context
    world_tone: str = Field(default="dramatic")
    story_outline: dict[str, Any] | None = None
    story_premise: str | None = Field(
        default=None,
        description=(
            "Player-stated pitch for what this story should be about "
            "(character-template plan Q3). A hard content constraint the "
            "Narrator carries forward into setting_anchor on every scene "
            "turn, not just the opening."
        ),
    )

    # Scene tracking
    scenes: list[UUID] = Field(default_factory=list)
    current_scene_id: UUID | None = None
    scenes_completed: int = 0
    # How many scenes the arc runs before it resolves. This is an upper
    # bound on the campaign's length, not the thing that drives the arc:
    # the arc moves when the ledger says it moved.
    scene_budget: int = Field(
        default=5,
        ge=3,
        description="Maximum number of scenes in the story arc before it resolves.",
    )

    # The story's ledger: one entry per finished scene, oldest first. It is
    # the campaign's memory and the input the arc is judged from.
    ledger_entries: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Ledger entries, one per finished scene, oldest first.",
    )
    # What the world did between scenes (NPC agenda moves). The next scene's
    # hook may pick these up.
    world_moves: list[str] = Field(
        default_factory=list,
        description="Off-screen moves the world made since the last scene ended.",
    )

    # Flow control
    story_complete: bool = False

    # Arc evaluation (Phase A.1)
    arc_label: str = Field(
        default="rising_action",
        description="Current narrative arc phase: rising_action, climax, falling_action, resolution, new_thread",
    )
    tension_score: float = Field(
        default=0.3,
        ge=0.0,
        le=1.0,
        description="Narrative tension from 0 (calm) to 1 (peak)",
    )
    active_threads: list[str] = Field(
        default_factory=list,
        description="Open plot threads still in play",
    )
    completed_threads: list[str] = Field(
        default_factory=list,
        description="Resolved plot threads",
    )
    next_scene_type: str | None = Field(
        default=None,
        description="Suggested next scene type: action, dialogue, exploration, rest, combat, revelation",
    )
    scene_hook: str | None = Field(
        default=None,
        description="LLM-generated hook or prompt for the next scene.",
    )
    scenes_history: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Summaries of completed scenes for arc evaluation context",
    )

    # Session-Zero table agreements (lines + veils) — P-19 redesign. These
    # are session-scoped player constraints, not canon; the resolver/narrator
    # consume them as context but they are never written to Neo4j.
    agreements_lines: list[str] = Field(
        default_factory=list,
        description="Subjects that must never be depicted or introduced.",
    )
    agreements_veils: list[str] = Field(
        default_factory=list,
        description="Subjects that may exist but must fade to black.",
    )


# =============================================================================
# NODES
# =============================================================================


async def init_story(state: StoryState) -> dict[str, Any]:
    """
    Bootstrap story and scene initialization.

    This node ensures that:
    1. The story exists in Neo4j (creates it if needed)
    2. The story outline exists in MongoDB (creates it if needed)
    3. The first scene exists in MongoDB (creates it if needed)

    This improved bootstrap supports complex campaign setups and "Session Zero" flows.

    Writes: Story node to Neo4j via CanonKeeper (if new story), Scene doc to MongoDB.
    """
    factory = get_agent_factory()
    ck = factory.create_canonkeeper()

    # Step 1: Ensure story exists in Neo4j
    story_exists = await ck.story_exists(state.story_id)

    if not story_exists:
        # Create the story in Neo4j with default values
        await ck.create_story(
            story_id=state.story_id,
            universe_id=state.universe_id,
            title=f"Story {state.story_id}",
            story_type="campaign",
        )

    # Step 2: Carry tone from state/session bootstrap. Avoid an extra Neo4j
    # read here; StoryLoop must be able to bootstrap even when universe metadata
    # is unavailable or the graph store is degraded.
    tone = state.world_tone or "dramatic"

    # Step 3: Load or create story outline in MongoDB
    story_outline = await _load_story_outline(state.story_id)
    if not story_outline:
        story_outline = await _create_story_outline(state.story_id, state.universe_id)

    # Step 4: Ensure first scene exists in MongoDB
    if not state.current_scene_id:
        scene_id = await _create_scene(state.story_id, state.universe_id, order=0)
        return {
            "story_outline": story_outline,
            "scenes": [scene_id],
            "current_scene_id": scene_id,
            "world_tone": tone,
        }

    return {"story_outline": story_outline, "world_tone": tone}


async def run_scene(state: StoryState) -> dict[str, Any]:
    """
    Delegate to SceneLoop for the current scene.

    This node is called after a scene has completed (driven externally by
    the CLI REPL via SceneLoop.run() / SceneLoop.finalize()).  It records
    the outcome at story level so the graph can decide whether to
    transition or finalize.
    """
    # The CLI layer drives user input into SceneLoop directly.
    # This node merely records the scene completion count so the graph
    # can route correctly on the next advance() call.
    completed = state.scenes_completed
    return {"scenes_completed": completed, "scenes_history": state.scenes_history}


async def _plan_next_scene(state: StoryState) -> dict:
    """
    DSPy-powered story planning helper.
    """
    factory = get_agent_factory()
    agent = factory.create_story_agent()
    return await agent._plan_next_scene(state)


async def evaluate_arc(state: StoryState) -> dict[str, Any]:
    """
    Evaluate the narrative arc after each scene.
    Delegates to StoryAgent.
    """
    factory = get_agent_factory()
    agent = factory.create_story_agent()
    return await agent.evaluate_arc(state)


async def transition_scene(state: StoryState) -> dict[str, Any]:
    """
    Create the next scene using arc evaluation context.
    Delegates to StoryAgent.
    """
    factory = get_agent_factory()
    agent = factory.create_story_agent()
    return await agent.transition_scene(state)


async def simulate_world_advance(state: StoryState) -> dict[str, Any]:
    """
    S-Tick: Resolve off-screen faction agency and environmental shifts.
    Delegates to StoryAgent.
    """
    factory = get_agent_factory()
    agent = factory.create_story_agent()
    return await agent.simulate_world_advance(state)


async def finalize_story(state: StoryState) -> dict[str, Any]:
    """
    Write story completion to Neo4j via CanonKeeper.
    Delegates to StoryAgent.
    """
    factory = get_agent_factory()
    agent = factory.create_story_agent()
    return await agent.finalize_story(state)


def route_after_scene(state: StoryState) -> str:
    """Continue story or finalize."""
    if state.story_complete:
        return "finalize"
    return "transition"


# =============================================================================
# GRAPH CONSTRUCTION
# =============================================================================


def build_story_graph() -> StateGraph:
    """Build the Story Loop StateGraph."""
    graph = StateGraph(StoryState)

    graph.add_node("init_story", init_story)
    graph.add_node("run_scene", run_scene)
    graph.add_node("evaluate_arc", evaluate_arc)
    graph.add_node("world_advance", simulate_world_advance)
    graph.add_node("transition", transition_scene)
    graph.add_node("finalize", finalize_story)

    graph.set_entry_point("init_story")
    # The interactive SceneLoop is driven externally by the UI/CLI.  Keeping
    # bootstrap as the only automatic edge prevents start_or_resume() from
    # recursively creating scenes until LangGraph hits its recursion limit.
    graph.add_edge("init_story", END)
    # After scene completion: evaluate arc → transition or finalize
    graph.add_edge("run_scene", "evaluate_arc")
    graph.add_conditional_edges(
        "evaluate_arc",
        route_after_scene,
        {"transition": "transition", "finalize": "finalize"},
    )
    graph.add_edge("transition", END)
    graph.add_edge("finalize", END)

    return graph


# =============================================================================
# HELPERS
# =============================================================================


async def _load_story_outline(story_id: UUID) -> dict[str, Any] | None:
    """Load a story outline document as a plain dict."""
    return await run_sync_read(mongodb_get_story_outline, story_id)


async def _create_story_outline(story_id: UUID, universe_id: UUID) -> dict[str, Any]:
    """Create the minimal story outline required before scene play starts."""
    from monitor_data.schemas.story_outlines import StoryOutlineCreate

    params = StoryOutlineCreate(
        story_id=story_id,
        theme="dramatic campaign",
        premise="Session started from the play loop.",
    )
    created = await run_sync_read(mongodb_create_story_outline, params)  # type: ignore[var-annotated]
    outline = created.model_dump(mode="json") if hasattr(created, "model_dump") else dict(created)
    outline.setdefault("universe_id", str(universe_id))
    return outline


async def _create_scene(
    story_id: UUID,
    universe_id: UUID,
    order: int,
    temporal_mode: Any = "present",
    purpose: str = "New Scene",
    time_description: str = "The present",
) -> UUID:
    """Insert a new scene document in MongoDB and return its UUID."""
    from monitor_data.schemas.base import SceneStatus, TemporalMode
    from monitor_data.schemas.scenes import SceneCreate

    mode_val = temporal_mode.value if hasattr(temporal_mode, "value") else temporal_mode

    scene_params = SceneCreate(
        story_id=story_id,
        universe_id=universe_id,
        title=f"Scene {order}",
        purpose=purpose,
        narrative_order=order,
        temporal_mode=TemporalMode(mode_val) if isinstance(mode_val, str) else mode_val,
        time_description=time_description,
        status=SceneStatus.ACTIVE,
    )
    result = await run_sync_read(mongodb_create_scene, scene_params)  # type: ignore[var-annotated]
    scene_id = result.get("scene_id") if isinstance(result, dict) else result.scene_id
    return scene_id  # type: ignore[return-value]


async def _tick_npc_agendas(universe_id: UUID) -> list[str]:
    """Advance the off-screen NPC agendas of one universe.

    ``neo4j_tick_agendas`` is a shared Neo4j write tool: the authority matrix
    in ``monitor_data.middleware.auth`` names ``StoryLoop`` among the agents
    allowed to call it, so the tick goes through the data-layer server — the
    same client every other tool call in this layer uses — under the story
    loop's own identity.

    Args:
        universe_id: The universe whose NPCs move on.

    Returns:
        The agenda moves the tool reported.

    Raises:
        AgendaTickError: The tool reported an authorization, validation or
            execution error, or answered with something other than a list of
            moves.
    """
    from monitor_data.server import call_tool as server_call_tool

    contents = await server_call_tool(
        "neo4j_tick_agendas",
        {"universe_id": str(universe_id), "agent_type": "StoryLoop"},
    )
    if not contents:
        raise AgendaTickError("neo4j_tick_agendas returned no result")

    text = contents[0].text
    if text.startswith(_TOOL_ERROR_PREFIXES):
        raise AgendaTickError(f"neo4j_tick_agendas failed: {text}")

    try:
        moves = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgendaTickError(f"neo4j_tick_agendas answered with no JSON: {text}") from exc

    if not isinstance(moves, list):
        raise AgendaTickError(f"neo4j_tick_agendas answered with {type(moves).__name__}, not a list of moves")
    return [str(move) for move in moves]


async def _read_scene_turns(scene_id: UUID, limit: int = 100) -> list[dict[str, Any]]:
    """Read the turns of a scene from MongoDB, oldest first.

    A scene with no readable transcript yields an empty list: the ledger
    still gets an entry, it just has nothing to summarise.
    """
    from monitor_data.tools.mongodb_tools.scenes import mongodb_get_recent_turns

    try:
        turns = await run_sync_read(mongodb_get_recent_turns, scene_id, limit)  # type: ignore[var-annotated]
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _read_scene_turns)
        logger.warning("Could not read the turns of scene %s: %s", scene_id, exc)
        return []
    if not isinstance(turns, list):
        return []
    return [turn for turn in turns if isinstance(turn, dict)]


# The documented bounds of one scene's experience award (P-21): a small
# bounded range the model's judgment is clamped into.
_XP_AWARD_MIN = 1
_XP_AWARD_MAX = 10


async def _judge_scene_xp(ledger_entry: dict[str, Any]) -> tuple[int, str]:
    """How much experience the finished scene is worth (P-21).

    A typed LIGHT-tier model judgment (``StoryXpAwardSignature``) over the
    scene's own ledger entry — what happened, what it changed, where the arc
    stood — never a formula over length, turns and counters (the
    de-heuristic principle). The award is clamped to its documented bounds
    (1..10) and only ever offered: nothing is applied until the player
    chooses an upgrade.

    A failure is recorded (RoleplayErrorRecorder) and falls back to the
    minimum award, so the offer still reaches the player.
    """
    from monitor_agents.story.story import StoryXpAwardModule

    module = StoryXpAwardModule()

    def _judge() -> Any:
        return module.forward(ledger_entry=json.dumps(ledger_entry, default=str))

    try:
        prediction = await asyncio.to_thread(_judge)
    except Exception as exc:  # noqa: BLE001  # reason: recorded below, the offer still reaches the player (in _judge_scene_xp)
        logger.warning("Could not judge the XP of the scene: %s", exc)
        await RoleplayErrorRecorder.record(
            source=RoleplayErrorSource.STORY_LOOP,
            category=RoleplayErrorCategory.LLM,
            message=f"scene_xp_judgement_failed: {exc}",
            fatal=False,
        )
        return _XP_AWARD_MIN, "the scene happened; the model could not judge its worth"

    raw = getattr(prediction, "xp_award", _XP_AWARD_MIN)
    try:
        award = int(raw)
    except (TypeError, ValueError):
        award = _XP_AWARD_MIN
    award = max(_XP_AWARD_MIN, min(_XP_AWARD_MAX, award))
    reason = str(getattr(prediction, "reason", "") or "").strip()
    return award, reason


# =============================================================================
# PUBLIC API
# =============================================================================


class StoryLoop:
    """Manages the campaign-level state machine for a story arc."""

    def __init__(self, story_id: UUID, universe_id: UUID, owner_id: str | UUID | None = None) -> None:
        self.story_id = story_id
        self.universe_id = universe_id
        # Acting owner (multi-tenancy): bound around every state-changing call
        # so write-tool ownership assertions see it (see monitor_data.tenancy).
        self.owner_id = str(owner_id) if owner_id is not None else None
        self._graph = build_story_graph()

    @owner_scoped
    async def start_or_resume(self) -> dict[str, Any]:
        """Start a new story or resume from checkpoint."""
        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = f"story-{self.story_id}"
            config = {"configurable": {"thread_id": thread_id}}

            # A story already under way keeps the state it checkpointed —
            # re-running the graph here would reset it.
            snapshot = await compiled.aget_state(config)  # type: ignore[arg-type]
            if snapshot.values:
                return dict(snapshot.values)

            initial = StoryState(
                story_id=self.story_id,
                universe_id=self.universe_id,
                owner_id=self.owner_id,
            )
            initial = await self._seed_in_game_time(initial)
            result = await compiled.ainvoke(initial.model_dump(), config=config)
            return result

    async def load_checkpoint_state(self) -> dict[str, Any]:
        """Read the story's persisted state without running the graph.

        The story's state lives in the MongoDB checkpoint, so a backend
        restart changes nothing the Narrator sees. This is the read-only
        view of that checkpoint: it never bootstraps a story.
        """
        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = f"story-{self.story_id}"
            config = {"configurable": {"thread_id": thread_id}}
            snapshot = await compiled.aget_state(config)  # type: ignore[arg-type]
            return dict(snapshot.values) if snapshot.values else {}

    async def _seed_in_game_time(self, state: StoryState) -> StoryState:
        """Give a story its in-game clock, once.

        The clock comes from the world (the story's own date, the world seed
        or a model estimate), not from a fixed year.
        """
        if state.in_game_time_source is not None:
            return state
        factory = get_agent_factory()
        agent = factory.create_story_agent()
        start_time, source = await agent.seed_in_game_time(state.universe_id, state.story_id)
        return state.model_copy(update={"in_game_time": start_time, "in_game_time_source": source})

    async def plan_next_scene(self, state: StoryState) -> dict:
        """Thin wrapper for external callers to plan the next scene beat."""
        return await _plan_next_scene(state)

    @owner_scoped
    async def advance(self, story_complete: bool = False) -> dict[str, Any]:
        """Advance the story state after a scene completes."""
        state = StoryState(
            story_id=self.story_id,
            universe_id=self.universe_id,
            story_complete=story_complete,
            # The scene this call follows has been played.
            scenes_completed=1,
        )
        if story_complete:
            await finalize_story(state)
            return {"story_complete": True}

        world_update: dict[str, Any] = {}
        try:
            world_update = await simulate_world_advance(state)
            state = state.model_copy(update=world_update)
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in advance)
            logger.warning(
                "Story world-advance failed for story %s",
                self.story_id,
                exc_info=True,
            )

        transition_update = await transition_scene(state)
        return {
            **state.model_dump(),
            **world_update,
            **transition_update,
        }

    @owner_scoped
    async def complete_current_scene(
        self,
        scene_id: UUID,
        outcome: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Mark the current scene as completed and advance the story graph.

        Flow: run_scene → ledger → evaluate_arc → (transition/create_next | finalize_story)

        Called by the CLI/UI after SceneLoop.finalize() returns.  Creates the
        next scene (or finalizes the story) based on arc evaluation.

        Args:
            scene_id: The scene that just finished.
            outcome: Metadata from SceneLoop (including total_minutes_passed).

        Returns:
            Updated StoryState dict.
        """
        # A finished scene advances the story; the story itself ends when its
        # arc resolves, or when the caller says so outright.
        force_complete = bool((outcome or {}).get("story_complete", False))
        duration = int((outcome or {}).get("total_minutes_passed") or 0)

        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = f"story-{self.story_id}"
            config = {"configurable": {"thread_id": thread_id}}

            # Load current checkpoint state. A read failure must not pass for
            # "no story yet" — that would silently restart the campaign and
            # overwrite its checkpoint.
            current = await compiled.aget_state(config)  # type: ignore[arg-type]
            state_values = dict(current.values) if current.values else {}

            # Build state with scene completion context, keeping every other
            # checkpointed field (in-game time, agreements, player pitch).
            previous_scenes = list(state_values.get("scenes", []))
            previous_history = list(state_values.get("scenes_history", []))
            previous_threads = list(state_values.get("active_threads", []))
            previous_completed = list(state_values.get("completed_threads", []))
            previous_ledger = list(state_values.get("ledger_entries", []))
            # A story that already resolved stays resolved.
            story_complete = force_complete or bool(state_values.get("story_complete", False))

            run_state = StoryState.model_validate(
                {
                    **state_values,
                    "story_id": self.story_id,
                    "universe_id": self.universe_id,
                    "current_scene_id": scene_id,
                    "story_complete": story_complete,
                    "last_scene_duration_minutes": duration,
                    "scenes": previous_scenes,
                    "scenes_completed": state_values.get("scenes_completed", 0) + 1,
                    "scenes_history": previous_history,
                    "active_threads": previous_threads,
                    "completed_threads": previous_completed,
                    "ledger_entries": previous_ledger,
                }
            )

            # A story that has never been given a clock gets one now.
            run_state = await self._seed_in_game_time(run_state)

            # Where the time goes after a scene, step by step (M-36).
            clock = time.monotonic()
            steps: dict[str, float] = {}

            def lap(step: str) -> None:
                nonlocal clock
                now = time.monotonic()
                steps[step] = round(now - clock, 1)
                clock = now

            # Step 1: Run world simulation (advances the in-game clock)
            scene_start_time = run_state.in_game_time
            world_update: dict[str, Any] = {}
            try:
                world_update = await simulate_world_advance(run_state)
                run_state = run_state.model_copy(update=world_update)
            except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in complete_current_scene)
                logger.warning(
                    "Story world-advance failed after scene %s",
                    scene_id,
                    exc_info=True,
                )
            lap("simulation_s")
            scene_end_time = run_state.in_game_time
            if scene_end_time <= scene_start_time:
                scene_end_time = scene_start_time + timedelta(minutes=duration)

            # Step 2: NPC Agenda Tick (ST-1) — the world moves between scenes
            agenda_moves: list[str] = []
            try:
                agenda_moves = await _tick_npc_agendas(self.universe_id)
            except AgendaTickError as exc:
                # A failed tick must not cost the player their scene
                # transition, but it must not vanish either: the error is
                # recorded so it can be looked up afterwards.
                await RoleplayErrorRecorder.record(
                    source=RoleplayErrorSource.STORY_LOOP,
                    category=RoleplayErrorCategory.NPC_AGENDA_TICK_FAILED,
                    message=str(exc),
                    universe_id=self.universe_id,
                    story_id=self.story_id,
                )
            if agenda_moves:
                logger.info(
                    "NPC agenda tick: %d moves for universe %s",
                    len(agenda_moves),
                    self.universe_id,
                )
            run_state = run_state.model_copy(update={"world_moves": agenda_moves})
            lap("agendas_s")

            # Step 3: The ledger entry for the scene that just ended. It is
            # written before the arc is judged, because the arc is judged
            # from the ledger.
            ledger_entry = await self._write_ledger_entry(
                run_state,
                scene_id=scene_id,
                agenda_moves=agenda_moves,
                start_time=scene_start_time,
                end_time=scene_end_time,
            )
            if ledger_entry:
                run_state = run_state.model_copy(update={"ledger_entries": [*run_state.ledger_entries, ledger_entry]})
            lap("ledger_s")

            if story_complete:
                await finalize_story(run_state)
                await compiled.aupdate_state(
                    config,  # type: ignore[arg-type]
                    run_state.model_dump(),
                    as_node="init_story",
                )
                return {
                    **run_state.model_dump(),
                    "agenda_moves": agenda_moves,
                    "completed_scene_id": scene_id,
                }

            # Step 4: Evaluate arc
            arc_update = await evaluate_arc(run_state)
            run_state = run_state.model_copy(update=arc_update)
            lap("arc_s")

            # P-21: Progression Phase
            # Trigger progression if we are in resolution phase or a downtime scene just ended
            progression_update: dict[str, Any] = {}
            if arc_update.get("arc_label") == "resolution" or (outcome or {}).get("scene_purpose") == "rest":
                from monitor_agents.loops.progression_loop import ProgressionLoop

                # We need the PC's entity_id. For now assume it's in the outcome or we find it.
                pc_id = (outcome or {}).get("actor_id")
                if pc_id:
                    prog_loop = ProgressionLoop(entity_id=UUID(str(pc_id)), universe_id=self.universe_id)
                    # The XP is a model judgment over the scene's own ledger
                    # entry (join task 8), and nothing is applied until the
                    # player picks an upgrade.
                    available_xp, xp_reason = await _judge_scene_xp(ledger_entry or {})
                    prog_res = await prog_loop.start(available_xp=available_xp)
                    progression_update = {
                        "progression_options": prog_res,
                        "available_xp": available_xp,
                        "xp_reason": xp_reason,
                        "progression_pending": True,
                    }

            if arc_update.get("story_complete"):
                await finalize_story(run_state)
                await compiled.aupdate_state(
                    config,  # type: ignore[arg-type]
                    run_state.model_dump(),
                    as_node="init_story",
                )
                return {
                    **run_state.model_dump(),
                    **progression_update,
                    "agenda_moves": agenda_moves,
                    "completed_scene_id": scene_id,
                }

            # Step 5: Create next scene via transition
            transition_update = await transition_scene(run_state)
            lap("next_scene_s")
            logger.info("Scene %s: the story advanced in %s", scene_id, steps)
            checkpoint_state = {**run_state.model_dump(), **transition_update}
            await compiled.aupdate_state(
                config,  # type: ignore[arg-type]
                checkpoint_state,
                as_node="init_story",
            )
            return {
                **checkpoint_state,
                **progression_update,
                "agenda_moves": agenda_moves,
                "completed_scene_id": scene_id,
            }

    async def _write_ledger_entry(
        self,
        state: StoryState,
        *,
        scene_id: UUID,
        agenda_moves: list[str],
        start_time: datetime,
        end_time: datetime,
    ) -> dict[str, Any]:
        """Write the ledger entry for a scene that just ended.

        The scene's transcript is read from MongoDB so the entry describes
        what was actually played. A ledger that cannot be written is recorded
        as an error and the campaign carries on without it.
        """
        factory = get_agent_factory()
        agent = factory.create_story_agent()
        turns = await _read_scene_turns(scene_id)
        return await agent.write_ledger_entry(
            state,
            scene_id=scene_id,
            scene_turns=turns,
            agenda_moves=agenda_moves,
            start_time=start_time,
            end_time=end_time,
        )

    @owner_scoped
    async def create_flashback(
        self,
        purpose: str,
        time_description: str,
    ) -> dict[str, Any]:
        """
        Create a flashback scene and advance the story graph to it.
        """
        from monitor_data.schemas.base import TemporalMode

        with MongoDBSaver.from_conn_string(settings.mongodb_uri) as checkpointer:
            compiled = self._graph.compile(checkpointer=checkpointer)
            thread_id = f"story-{self.story_id}"
            config = {"configurable": {"thread_id": thread_id}}

            # Fetch current state to get next order
            state = await compiled.aget_state(config)  # type: ignore[arg-type]
            next_order = state.values.get("scenes_completed", 0)

            scene_id = await _create_scene(
                self.story_id,
                self.universe_id,
                order=next_order,
                temporal_mode=TemporalMode.FLASHBACK,
                purpose=purpose,
                time_description=time_description,
            )

            # Update state with the new flashback scene
            await compiled.aupdate_state(
                config,  # type: ignore[arg-type]
                {
                    "scenes": state.values.get("scenes", []) + [scene_id],
                    "current_scene_id": scene_id,
                    "scenes_completed": next_order + 1,
                },
            )

            # Return the values from the updated state
            new_state = await compiled.aget_state(config)  # type: ignore[arg-type]
            return new_state.values

    @owner_scoped
    async def finalize(self) -> dict[str, Any]:
        """Finalize the story — mark complete in Neo4j via CanonKeeper."""
        result = await self.advance(story_complete=True)
        return result

    # ------------------------------------------------------------------
    # P-6: Story completion (active -> completed -> archived)
    # ------------------------------------------------------------------

    @owner_scoped
    async def complete_story(
        self,
        current_status: str = "active",
        include_recap: bool = True,
    ) -> dict[str, Any]:
        """Mark this story as completed.

        Validates the status transition (default: ``active`` -> ``completed``),
        writes the completion to Neo4j via CanonKeeper, and optionally
        generates a story recap.

        Args:
            current_status: The current StoryStatus value (default "active").
            include_recap: Whether to generate a recap from scene history.

        Returns:
            Dict with keys: ``story_id``, ``previous_status``,
            ``new_status``, ``recap`` (if ``include_recap``).

        Raises:
            ValueError: If the transition is invalid.
        """
        from monitor_data.schemas.base import StoryStatus, transition_story_status

        try:
            current = StoryStatus(current_status)
        except ValueError as exc:
            raise ValueError(f"Unknown current status: {current_status!r}") from exc

        if not transition_story_status(current, StoryStatus.COMPLETED):
            raise ValueError(f"Cannot transition story from {current.value!r} to {StoryStatus.COMPLETED.value!r}")

        from monitor_agents.canonkeeper.agent import CanonKeeper
        from monitor_agents.utils.metrics import AsyncTimer, metrics
        from monitor_agents.utils.resilience import get_breaker

        metrics.incr("story.complete.attempted")
        ck_breaker = get_breaker("neo4j")

        async with AsyncTimer("story.complete.duration_ms"):
            ck = CanonKeeper()
            try:
                await ck_breaker.call(ck.finalize_story, story_id=self.story_id)
                metrics.incr("story.complete.success")
            except Exception:
                metrics.incr("story.complete.failure")
                raise

        result: dict[str, Any] = {
            "story_id": str(self.story_id),
            "previous_status": current.value,
            "new_status": StoryStatus.COMPLETED.value,
        }

        if include_recap:
            try:
                result["recap"] = await build_story_recap(story_id=self.story_id, universe_id=self.universe_id)
            except Exception as exc:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in complete_story)
                # Recap failure must not block story completion
                logger.warning("Story recap failed for %s: %s", self.story_id, exc)
                result["recap"] = {
                    "error": str(exc),
                    "scenes": [],
                    "total_scenes": 0,
                    "arc_progression": [],
                }

        return result

    @owner_scoped
    async def archive_story(self, current_status: str = "completed") -> dict[str, Any]:
        """Archive a completed (or abandoned) story.

        Args:
            current_status: The current StoryStatus value (default "completed").

        Returns:
            Dict with keys: ``story_id``, ``previous_status``, ``new_status``.

        Raises:
            ValueError: If the transition is invalid.
        """
        from monitor_data.schemas.base import StoryStatus, transition_story_status

        try:
            current = StoryStatus(current_status)
        except ValueError as exc:
            raise ValueError(f"Unknown current status: {current_status!r}") from exc

        if not transition_story_status(current, StoryStatus.ARCHIVED):
            raise ValueError(f"Cannot transition story from {current.value!r} to {StoryStatus.ARCHIVED.value!r}")

        from monitor_agents.canonkeeper.agent import CanonKeeper

        ck = CanonKeeper()
        await ck.call_tool(
            "neo4j_update_story_status",
            {
                "story_id": str(self.story_id),
                "status": StoryStatus.ARCHIVED.value,
                "completed_at": "archive",
            },
        )

        return {
            "story_id": str(self.story_id),
            "previous_status": current.value,
            "new_status": StoryStatus.ARCHIVED.value,
        }

    @owner_scoped
    async def abandon_story(self, current_status: str = "active") -> dict[str, Any]:
        """Abandon a story that's still active (or planned).

        Args:
            current_status: The current StoryStatus value (default "active").

        Returns:
            Dict with keys: ``story_id``, ``previous_status``, ``new_status``.

        Raises:
            ValueError: If the transition is invalid.
        """
        from monitor_data.schemas.base import StoryStatus, transition_story_status

        try:
            current = StoryStatus(current_status)
        except ValueError as exc:
            raise ValueError(f"Unknown current status: {current_status!r}") from exc

        if not transition_story_status(current, StoryStatus.ABANDONED):
            raise ValueError(f"Cannot transition story from {current.value!r} to {StoryStatus.ABANDONED.value!r}")

        from monitor_agents.canonkeeper.agent import CanonKeeper

        ck = CanonKeeper()
        await ck.call_tool(
            "neo4j_update_story_status",
            {
                "story_id": str(self.story_id),
                "status": StoryStatus.ABANDONED.value,
                "completed_at": "abandoned",
            },
        )

        return {
            "story_id": str(self.story_id),
            "previous_status": current.value,
            "new_status": StoryStatus.ABANDONED.value,
        }


# =============================================================================
# P-6: STORY RECAP BUILDER
# =============================================================================


async def build_story_recap(story_id: UUID, universe_id: UUID) -> dict[str, Any]:
    """Build a story recap from scene history.

    The recap is a pure aggregation (no LLM) that summarizes the scenes
    completed in the story. Used by ``StoryLoop.complete_story`` to
    persist a final summary to MongoDB and surface it in the UI.

    Args:
        story_id: The story to recap.
        universe_id: The universe the story belongs to.

    Returns:
        Dict with keys: ``scenes``, ``total_scenes``, ``arc_progression``,
        ``generated_at``.
    """
    from datetime import datetime

    from monitor_data.schemas.scenes import SceneFilter

    from monitor_agents.utils.db_readers import (
        run_sync_read,
    )

    try:
        filter_obj = SceneFilter(story_id=story_id, universe_id=universe_id, limit=100)
        scenes_response = await run_sync_read(mongodb_list_scenes, filter_obj)  # type: ignore[var-annotated]
    except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in build_story_recap)
        logger.warning("Failed to fetch scenes for recap: %s", exc)
        scenes_response = {}

    raw_scenes: list[dict[str, Any]] = []
    if isinstance(scenes_response, dict):
        raw_scenes = list(scenes_response.get("scenes", []) or [])
    elif isinstance(scenes_response, list):
        raw_scenes = scenes_response

    arc_progression: list[str] = []
    scene_summaries: list[dict[str, Any]] = []
    for scene in raw_scenes:
        scene_dict = scene.model_dump(mode="json") if hasattr(scene, "model_dump") else dict(scene)
        scene_summaries.append(
            {
                "scene_id": str(scene_dict.get("scene_id") or scene_dict.get("id", "")),
                "title": scene_dict.get("title", "Untitled"),
                "purpose": scene_dict.get("purpose"),
                "narrative_order": scene_dict.get("narrative_order"),
            }
        )
        purpose = scene_dict.get("purpose")
        if purpose:
            arc_progression.append(str(purpose))

    return {
        "scenes": scene_summaries,
        "total_scenes": len(scene_summaries),
        "arc_progression": arc_progression,
        "generated_at": datetime.now(UTC).isoformat(),
    }


# =============================================================================
# P-6: STORY OUTLINE / BEAT / ENCOUNTER / SCHEDULE HELPERS
# (ST-1, ST-2, ST-6, ST-7)
# =============================================================================


def build_story_outline(
    scenes: list[dict[str, Any]] | None = None,
    *,
    max_beats: int = 8,
) -> dict[str, Any]:
    """Build a story outline from scene history (ST-1).

    Pure function: groups scenes into beats by ``narrative_order`` and
    produces a hierarchical outline ready for UI display or further
    generation.

    Args:
        scenes: Optional scene dicts (must have ``title``, ``narrative_order``).
        max_beats: Maximum number of beats to include.

    Returns:
        Dict with: ``beats`` (list of beat dicts), ``total_scenes``,
        ``total_beats``.
    """
    if not scenes:
        return {"beats": [], "total_scenes": 0, "total_beats": 0}

    sorted_scenes = sorted(scenes, key=lambda s: s.get("narrative_order") or 0)
    beats: list[dict[str, Any]] = []
    for index, scene in enumerate(sorted_scenes[:max_beats]):
        beats.append(
            {
                "beat_index": index,
                "title": scene.get("title", f"Scene {index + 1}"),
                "purpose": scene.get("purpose"),
                "scene_count": 1,
            }
        )

    return {
        "beats": beats,
        "total_scenes": len(scenes),
        "total_beats": len(beats),
    }


def generate_beats(
    outline: dict[str, Any],
    *,
    beats_per_arc: int = 3,
) -> list[dict[str, Any]]:
    """Decompose an outline into individual narrative beats (ST-2).

    Pure function: takes an outline produced by ``build_story_outline``
    and produces a flat list of beats with structural labels
    (setup, complication, climax, resolution).

    Args:
        outline: An outline dict (from ``build_story_outline``).
        beats_per_arc: How many beats per arc phase.

    Returns:
        List of beat dicts with: ``beat_index``, ``label``, ``title``,
        ``arc_phase``.
    """
    base_beats = outline.get("beats", []) or []
    arc_phases = ["setup", "complication", "climax", "resolution"]
    flat_beats: list[dict[str, Any]] = []

    for beat in base_beats:
        for offset in range(beats_per_arc):
            arc_index = min(offset, len(arc_phases) - 1)
            flat_beats.append(
                {
                    "beat_index": len(flat_beats),
                    "label": f"{beat.get('title', f'Beat {len(flat_beats)}')} - {arc_phases[arc_index]}",
                    "title": beat.get("title"),
                    "arc_phase": arc_phases[arc_index],
                }
            )

    return flat_beats


def generate_encounter(
    location_type: str = "generic",
    *,
    difficulty: str = "medium",
    party_size: int = 4,
    party_level: int = 1,
    seed: int | None = None,
) -> dict[str, Any]:
    """Generate a context-aware random encounter (ST-6).

    Pure function: deterministic given a seed. Used by ``WorldArchitect``
    or any scene that needs a quick encounter.

    Args:
        location_type: ``forest`` / ``dungeon`` / ``city`` / ``road`` /
            ``generic``.
        difficulty: ``easy`` / ``medium`` / ``hard`` / ``deadly``.
        party_size: Number of PCs.
        party_level: Average party level.
        seed: Optional integer seed for deterministic output.

    Returns:
        Dict with: ``location_type``, ``difficulty``, ``enemies``,
        ``seed``.
    """
    import random

    rng = random.Random(seed) if seed is not None else random

    creature_table: dict[str, list[str]] = {
        "forest": ["Wolf", "Goblin Scout", "Bandit", "Awakened Tree", "Owlbear"],
        "dungeon": ["Skeleton", "Gelatinous Cube", "Cultist", "Mind Flayer", "Beholder"],
        "city": ["Pickpocket", "Drunken Brawler", "Spy", "Doppelganger", "Mage"],
        "road": ["Bandit", "Wolves", "Caravan Guard", "Centaur", "Roc"],
        "generic": ["Goblin", "Bandit", "Wolf", "Cultist", "Mage"],
    }

    diff_multiplier = {
        "easy": 0.5,
        "medium": 1.0,
        "hard": 1.5,
        "deadly": 2.0,
    }.get(difficulty, 1.0)

    base_count = max(1, int(party_size * party_level / 4))
    enemy_count = max(1, int(base_count * diff_multiplier))

    candidates = creature_table.get(location_type, creature_table["generic"])
    enemies: list[str] = []
    for _ in range(enemy_count):
        enemies.append(rng.choice(candidates))

    return {
        "location_type": location_type,
        "difficulty": difficulty,
        "party_size": party_size,
        "party_level": party_level,
        "enemies": enemies,
        "seed": seed,
    }


def schedule_event(
    *,
    in_game_time: datetime | None = None,
    trigger_after: timedelta | None = None,
    event_type: str = "world_tick",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Schedule a time-based event trigger (ST-7).

    Pure function: returns a schedule entry that the StoryLoop can
    queue and execute on the next world tick.

    Args:
        in_game_time: Absolute in-universe time the event should fire.
        trigger_after: Relative offset from now (UTC) for the event.
        event_type: Type of event (``world_tick``, ``scene_transition``,
            ``agenda_advance``, custom).
        payload: Optional dict of event-specific data.

    Returns:
        Dict with: ``scheduled_at``, ``event_type``, ``payload``,
        ``trigger_after_seconds``.
    """
    base = in_game_time or datetime.now(UTC)
    fire_at = base + trigger_after if trigger_after is not None else base

    trigger_seconds: float | None = None
    if trigger_after is not None:
        trigger_seconds = trigger_after.total_seconds()

    return {
        "scheduled_at": fire_at.isoformat() if isinstance(fire_at, datetime) else str(fire_at),
        "event_type": event_type,
        "payload": payload or {},
        "trigger_after_seconds": trigger_seconds,
    }
