"""
Narrator Agent — produces GM narrative prose for each turn.

LAYER: 2 (agents)
IMPORTS FROM: monitor_data (Layer 1), monitor_agents.prompts

Responsibilities:
- Generate immersive GM prose (via DSPy NarratorModule)
- Extract proposed world-state changes from DSPy output (single LLM call)
- Persist the GM turn record to MongoDB (via MCP tool)

Single-phase approach:
  DSPy ChainOfThought produces both narrative prose and proposed_changes
  (JSON array string) in one LLM call.  The proposed_changes are parsed
  and validated locally — no second LLM call needed.
"""

from __future__ import annotations

import json
import os
import re
import typing
from typing import Any
from uuid import UUID, uuid4

import structlog
from monitor_data.schemas.base import Speaker
from monitor_data.usage import QuotaExceededError

from monitor_agents.base import BaseAgent
from monitor_agents.dspy_runtime import resolve_dynamic_role
from monitor_agents.llm_errors import (
    LLMErrorClass,
    LLMProviderUnavailable,
    classify_llm_error,
)
from monitor_agents.narrator.narrator import (
    CompatCheckModule,
    NarratorModule,
)
from monitor_agents.services.roleplay_error_recorder import RoleplayErrorRecorder
from monitor_data.schemas.roleplay_errors import RoleplayErrorCategory, RoleplayErrorSource
from monitor_agents.utils.runtime_profile_support import (
    build_narrative_profile_context,
    build_tone_hints_from_profile,
    normalize_source_profile,
)
from monitor_agents.utils.tone_resolver import ToneResolver

logger = structlog.get_logger()

# Strip helper duplicated here to avoid a load-time circular import:
# monitor_agents.narrator.agent → monitor_agents.loops.scene_support →
# monitor_agents.loops.scene_loop → monitor_agents.agent_factory →
# monitor_agents.narrator.agent. The duplication is a regex + sub; behavior
# is locked in lockstep with scene_support.strip_entity_tags via the
# round-trip test in tests/test_entity_promotion_support.py
# (test_strip_round_trip_with_parse).
_ENTITY_TAG_STRIP_RE = re.compile(r"\[([^\]]+)\]\(entity:(?:anchor|flavor)\)")


def _strip_entity_tags(text: str) -> str:
    """Strip [Name](entity:anchor|flavor) tags from GM narration.

    Same regex + behavior as monitor_agents.loops.scene_support.strip_entity_tags.
    Kept inline here to break the load-time circular import. The two
    functions MUST stay in sync — the round-trip test in
    test_entity_promotion_support.py catches drift.
    """
    return _ENTITY_TAG_STRIP_RE.sub(r"\1", text or "")


if typing.TYPE_CHECKING:
    from monitor_agents.loops.story_loop import StoryState


class AgentToolAdapter:
    """Adapts BaseAgent.call_tool to the interface expected by ToneResolver."""

    def __init__(self, agent: BaseAgent):
        self.agent = agent

    async def mongodb_get_tone_library(self, library_id: UUID):  # type: ignore[no-untyped-def]
        result = await self.agent.call_tool("mongodb_get_tone_library", {"library_id": str(library_id)})
        if result:
            from monitor_data.schemas.tone_libraries import ToneLibraryResponse

            return ToneLibraryResponse(**result)
        return None

    async def mongodb_get_default_tone_library(self):  # type: ignore[no-untyped-def]
        result = await self.agent.call_tool("mongodb_get_default_tone_library", {})
        if result:
            from monitor_data.schemas.tone_libraries import ToneLibraryResponse

            return ToneLibraryResponse(**result)
        return None

    async def mongodb_get_tone_profiles_batch(self, profile_ids: list[UUID]):  # type: ignore[no-untyped-def]
        result = await self.agent.call_tool(
            "mongodb_get_tone_profiles_batch", {"profile_ids": [str(pid) for pid in profile_ids]}
        )
        return result or []

    async def mongodb_normalize_tag(self, tag: str):  # type: ignore[no-untyped-def]
        result = await self.agent.call_tool("mongodb_normalize_tag", {"tag": tag})
        return result or tag


def _table_talk_block(ooc_exchanges: Any, *, cap: int = 8, max_chars: int = 300) -> str:
    """Render OOC Q&A pairs as a labeled, capped context block ("" when empty)."""
    if not isinstance(ooc_exchanges, list) or not ooc_exchanges:
        return ""
    lines = ""
    count = 0
    for pair in ooc_exchanges[-cap:]:
        if not isinstance(pair, dict):
            continue
        q = str(pair.get("question") or "")[:max_chars].strip()
        a = str(pair.get("answer") or "")[:max_chars].strip()
        if not q and not a:
            continue
        lines += f"Q: {q}\nA: {a}\n"
        count += 1
    if not count:
        return ""
    return (
        "\n\nTABLE TALK (out-of-character discussion — background only; "
        "never reference this channel in fiction):\n" + lines
    )


def compute_pacing(turns_count: int, recent_proposal_count: int) -> dict[str, Any]:
    """Deterministic pacing signal from turn count + recent proposal count.

    - tempo (0..1): higher = more action recently.
    - phase: setup / rising / peak / falling / coda.
    """
    tempo = 0.4 + 0.04 * turns_count - 0.3 * recent_proposal_count
    tempo = max(0.0, min(1.0, tempo))
    if turns_count < 3:
        phase = "setup"
    elif tempo >= 0.7 and recent_proposal_count >= 1:
        phase = "peak"
    elif tempo <= 0.3 and turns_count > 5:
        phase = "falling"
    elif turns_count > 30:
        phase = "coda"
    else:
        phase = "rising"
    return {"tempo": round(tempo, 2), "phase": phase}


def _pace_block(pacing: Any) -> str:
    """Render the PACE block (single line). Empty when at defaults."""
    if not isinstance(pacing, dict):
        return ""
    tempo = pacing.get("tempo")
    phase = pacing.get("phase")
    if tempo is None or phase is None:
        return ""
    if tempo == 0.5 and phase == "setup":
        return ""
    return f"\n\nPACE: tempo={tempo:.2f} phase={phase}"


async def apply_npc_emotion_updates(state: Any, predicted: dict[str, str]) -> int:
    """Diff predicted NPC emotions against current NPCProfile and write changes.

    Resolves predicted NPC names to entity_ids via state.entity_context.
    For each (entity_id, emotion_after), checks the current
    current_emotional_state_by_universe[state.universe_id]; calls
    mongodb_update_npc_profile when different. Never raises — failures are
    logged. Returns the number of writes successfully completed.
    """
    if not isinstance(predicted, dict) or not predicted:
        return 0
    universe_id = getattr(state, "universe_id", None)
    universe_key = str(universe_id) if universe_id else None
    profiles = getattr(state, "npc_profiles", {}) or {}
    entities = getattr(state, "entity_context", []) or []
    name_to_id: dict[str, str] = {}
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        name = str(entity.get("name") or "").strip()
        eid = str(entity.get("id") or "").strip()
        if name and eid:
            name_to_id.setdefault(name.lower(), eid)

    from monitor_data.schemas.npc_profiles import NPCProfileUpdate
    from monitor_data.tools.mongodb_tools import mongodb_update_npc_profile
    import anyio

    writes = 0
    for name, emotion in predicted.items():
        key = str(name or "").strip().lower()
        if not key or not emotion:
            continue
        entity_id = name_to_id.get(key)
        if not entity_id:
            continue
        profile = profiles.get(entity_id) or {}
        emo_map = profile.get("current_emotional_state_by_universe") or {}
        current = str(emo_map.get(universe_key) or "").strip() if universe_key else ""
        emotion_clean = str(emotion).strip()
        if emotion_clean == current:
            continue
        try:
            update_params: dict[str, Any] = {
                "current_emotional_state": emotion_clean,
            }
            if universe_key:
                update_params["current_emotional_state_by_universe"] = {universe_key: emotion_clean}
            await anyio.to_thread.run_sync(
                mongodb_update_npc_profile,
                UUID(entity_id),
                NPCProfileUpdate(**update_params),
            )
            writes += 1
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in apply_npc_emotion_updates)
            logger.debug("apply_npc_emotion_updates: write failed for %s: %s", entity_id, exc)
    return writes


def _cast_block(cast_like: Any) -> str:
    """Render the CAST block (who is who + agency rule) for the prompt.

    Accepts a ``monitor_agents.cast.Cast``, its ``model_dump()`` dict, or
    anything else (returns ""). The block always carries the agency rule so
    the rule travels with the roster it governs (Phase 4 Task 2).
    """
    if not cast_like:
        return ""
    from monitor_agents.cast import Cast

    try:
        cast = cast_like if isinstance(cast_like, Cast) else Cast.model_validate(cast_like)
    except Exception:  # noqa: BLE001  # reason: malformed cast degrades to no block (in _cast_block)
        logger.debug("cast block render failed: unparseable cast", exc_info=True)
        return ""
    return cast.to_prompt_block()


def _npc_state_block(
    npc_profiles: Any,
    *,
    universe_id: str | None,
    player_id: str | None,
    npc_memories: Any = None,
    npc_facts: Any = None,
    npc_intents: Any = None,
    cap: int = 4,
    max_chars: int = 200,
) -> str:
    """Render per-NPC emotion + relationship + speech_style as a narrator block.

    Phase 4 (Tasks 7-9) adds, per NPC:
    - ``intent`` — the one-line beat intent the narrator may not contradict,
    - ``recalls`` — the NPC's top memories relevant to the current action,
    - ``knows`` — only facts the NPC witnessed, was told, or that are common
      knowledge (already filtered by the caller via ``cast.fact_visible_to``).

    Empty when no NPC has anything to render in the active universe+player
    partition. Capped at `cap` NPCs and `max_chars` chars per field.
    """
    if not isinstance(npc_profiles, dict) or not npc_profiles:
        if not npc_memories and not npc_facts and not npc_intents:
            return ""

    def _extras(raw: Any) -> dict[str, dict[str, Any]]:
        return dict(raw) if isinstance(raw, dict) else {}

    mem_map = _extras(npc_memories)
    fact_map = _extras(npc_facts)
    intent_map: dict[str, str] = {}
    intent_names: dict[str, str] = {}
    for item in npc_intents or []:
        if not isinstance(item, dict) or not item.get("intent"):
            continue
        key = str(item.get("entity_id") or "")
        intent_map[key] = str(item.get("intent") or "")[:max_chars].strip()
        intent_names[key] = str(item.get("name") or "")

    def _memories_for(key: str) -> list[str]:
        entry = mem_map.get(key) or {}
        raw = entry.get("memories") if isinstance(entry, dict) else entry
        return [str(m)[:max_chars].strip() for m in (raw or []) if str(m).strip()][:3]

    def _facts_for(key: str) -> list[str]:
        entry = fact_map.get(key) or {}
        raw = entry.get("facts") if isinstance(entry, dict) else entry
        return [str(f)[:max_chars].strip() for f in (raw or []) if str(f).strip()][:3]

    profiles = npc_profiles if isinstance(npc_profiles, dict) else {}
    ordered_keys = [str(k) for k in profiles]
    for key in [*mem_map, *fact_map, *intent_map]:
        if key not in ordered_keys:
            ordered_keys.append(key)

    rows: list[str] = []
    for key in ordered_keys[:cap]:
        profile = profiles.get(key)
        profile = profile if isinstance(profile, dict) else {}
        name = str(profile.get("name") or intent_names.get(key) or "").strip()
        if not name:
            entry = mem_map.get(key) or fact_map.get(key) or {}
            name = str(entry.get("name") or "") if isinstance(entry, dict) else ""
        name = name or "(unnamed)"
        name = name[:max_chars].strip()
        emo_map = profile.get("current_emotional_state_by_universe") or {}
        emo = str((emo_map.get(universe_id) if universe_id else None) or "").strip()[:max_chars]
        rel_map = (profile.get("relationship_states_by_universe") or {}).get(universe_id or "", {}) or {}
        rel = rel_map.get(player_id or "", {}) if isinstance(rel_map.get(player_id or ""), dict) else {}
        disposition = str(rel.get("disposition") or "")[:max_chars].strip()
        speech = str(profile.get("speech_style") or "")[:max_chars].strip()
        memories = _memories_for(key)
        facts = _facts_for(key)
        intent = intent_map.get(key, "")
        if not (emo or disposition or speech or memories or facts or intent):
            continue
        bits = []
        if emo:
            bits.append(f'emotion="{emo}"')
        if disposition:
            bits.append(f'disposition="{disposition}"')
        if speech:
            bits.append(f'speech_style="{speech}"')
        if intent:
            bits.append(f"intent: {intent}")
        if memories:
            bits.append("recalls: " + "; ".join(memories))
        if facts:
            bits.append("knows: " + "; ".join(facts))
        rows.append(f"- {name}: " + ", ".join(bits))
    if not rows:
        return ""
    return (
        "\n\nNPC STATE (use these in dialogue; play each NPC from their intent and "
        "what they know; do not contradict):\n" + "\n".join(rows) + "\n"
    )


def _opening_recap_block(text: str | None, *, max_chars: int | None = None) -> str:
    """Render the LAST SCENE line. Empty when no text.

    The recap is the previous scene's summary; it is shown in full, so the
    GM knows what happened last time instead of a fragment of it. Callers
    that need a hard limit can still pass ``max_chars``.
    """
    if not text:
        return ""
    collapsed = str(text).strip().replace("\n", " ")
    if max_chars is not None:
        collapsed = collapsed[:max_chars]
    return f"\n\nLAST SCENE: {collapsed}"


def _story_ledger_block(
    ledger_entries: Any,
    *,
    max_entries: int = 6,
    max_chars: int = 600,
) -> str:
    """Render the campaign's ledger as a labeled narrator block.

    The ledger is the campaign's memory: one entry per finished scene. It is
    rendered on every turn of a scene, so the GM knows what happened in the
    scenes before this one.
    """
    if not isinstance(ledger_entries, list) or not ledger_entries:
        return ""
    rows: list[str] = []
    for entry in ledger_entries[-max_entries:]:
        if not isinstance(entry, dict):
            continue
        summary = " ".join(str(entry.get("summary") or "").split())
        if not summary:
            continue
        index = entry.get("scene_index", "?")
        rows.append(f"- Scene {index}: {summary[:max_chars]}")
        questions = entry.get("open_questions") or []
        if isinstance(questions, list) and questions:
            listed = "; ".join(str(question) for question in questions[:3])
            rows.append(f"  Still open: {listed}")
    if not rows:
        return ""
    return (
        "\n\nCAMPAIGN LEDGER (what happened in earlier scenes — stay consistent "
        "with it, do not recap it verbatim):\n" + "\n".join(rows) + "\n"
    )


def _foreshadowing_block(open_items: Any, *, turns_count: int, cap: int = 5, max_chars: int = 200) -> str:
    """Render OPEN FORESHADOWING as a labeled narrator block (empty when none)."""
    if not isinstance(open_items, list) or not open_items:
        return ""
    rows: list[str] = []
    for item in open_items[:cap]:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "open") != "open":
            continue
        summary = str(item.get("summary") or "")[:max_chars].strip()
        target_turn = int(item.get("target_turn") or 0)
        if not summary:
            continue
        overdue = target_turn <= turns_count
        suffix = " (overdue — pay off soon)" if overdue else ""
        rows.append(f"- {summary} (target turn {target_turn}){suffix}")
    if not rows:
        return ""
    return "\n\nOPEN FORESHADOWING (pay off or reference these where natural):\n" + "\n".join(rows) + "\n"


def _recent_chat_block(recent_chat: Any, *, max_tokens: int = 500) -> str:
    """Render the raw chat tail as a labeled block, hard-capped by tokens."""
    if not isinstance(recent_chat, list) or not recent_chat:
        return ""
    from monitor_agents.token_budget import count_tokens

    lines: list[str] = []
    used = 0
    for item in reversed(recent_chat):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        label = "[OOC]" if str(item.get("mode") or "ic").lower() == "ooc" else "[IC]"
        line = f"{label} {item.get('role') or '?'}: {content}"
        cost = count_tokens(line)
        if used + cost > max_tokens:
            break
        lines.append(line)
        used += cost
    if not lines:
        return ""
    lines.reverse()
    return (
        "\n\nRECENT TABLE CONVERSATION (provenance labels, not content — "
        "never address OOC remarks in fiction):\n" + "\n".join(lines) + "\n"
    )


class Narrator(BaseAgent):
    """
    Generates GM narrative prose and extracts world-state change proposals.

    Called by:
    - scene_loop.narrate() — after Resolver produces a resolution
    - turn_loop.generate_response() — innermost turn generation
    """

    def __init__(self, agent_id: str = "narrator-1") -> None:
        super().__init__(agent_type="Narrator", agent_id=agent_id)
        self._narrator_module = NarratorModule()
        self._compat_check = CompatCheckModule()
        self._tone_resolver = ToneResolver(AgentToolAdapter(self))

    async def run(self) -> None:
        pass  # driven by loop nodes

    # ------------------------------------------------------------------
    # Primary entry point
    # ------------------------------------------------------------------

    async def narrate_turn(
        self,
        scene_id: UUID,
        user_input: str | None,
        resolution: dict[str, Any] | None,
        context: dict[str, Any],
        game_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        gm_profile: dict[str, Any] | None = None,
        lorebook_context: list[str] | None = None,
        story_state: StoryState | None = None,
        gm_verdict: Any | None = None,
        persist_turn: bool = True,
    ) -> dict[str, Any]:
        """
        Generate GM narrative for a single turn and persist it to MongoDB.

        The narrator is a DOWNSTREAM REFINER of the GMAgent verdict. When
        ``gm_verdict`` is provided, the narrator uses ``gm_verdict.narrative_draft``
        as the starting point and runs a smaller DSPy refinement pass to
        produce voice/pacing polish. When ``gm_verdict`` is ``None`` (legacy
        call), the narrator falls back to its full ChainOfThought-from-resolution
        path — useful when GMAgent is unavailable (test env, missing provider).

        Args:
            scene_id:     Current scene UUID.
            user_input:   Player's action/speech.
            resolution:   Resolver outcome dict (legacy field — used when
                          ``gm_verdict`` is None).
            context:      {entities, memories, turns} from ContextAssembly.
            game_context: Raw game-system MongoDB document.
            session_tone: Tone label from session (dramatic/grim/heroic/etc.).
            gm_profile:   Optional GMProfile dict.
            lorebook_context: Optional list of relevant lorebook entries.
            story_state:  Optional story state (arc, tension, threads).
            gm_verdict:   Optional GMVerdict (from GMAgent.decide). When present,
                          narrator refines ``narrative_draft`` instead of writing
                          from scratch.
            persist_turn: When False, skip writing the exchange to the scene's
                          turn log (used for OOC/meta calls with no real scene).

        Returns:
            {
                "narrative_text": str,
                "proposals":      List[dict],
                "turn_id":        str,
            }
        """
        # --- Path selection: refine the GM's draft, or generate from scratch ---
        if gm_verdict is not None:
            (
                narrative_text,
                raw_proposals,
                minutes_elapsed,
                suggested_actions,
                degraded,
            ) = await self._reconcile_gm_draft(  # type: ignore[no-untyped-call]
                gm_verdict=gm_verdict,
                resolution=resolution,
                user_input=user_input,
                context=context,
                game_context=game_context,
                session_tone=session_tone,
                gm_profile=gm_profile,
                lorebook_context=lorebook_context,
                story_state=story_state,
            )
        else:
            # --- Legacy path: single LLM call from resolution dict ---
            (
                narrative_text,
                raw_proposals,
                minutes_elapsed,
                suggested_actions,
                degraded,
            ) = await self._generate_narrative_and_proposals(
                user_input=user_input,
                resolution=resolution,
                context=context,
                game_context=game_context,
                session_tone=session_tone,
                gm_profile=gm_profile,
                lorebook_context=lorebook_context,
                story_state=story_state,
            )

        combat_narrative = (context or {}).get("combat_narrative", "")
        if combat_narrative:
            narrative_text = f"{narrative_text}\n\n{combat_narrative}".strip()

        # --- Persist turn to MongoDB ---
        # OOC/meta calls (persist_turn=False) run against a synthetic scene id
        # — persisting would 404 on mongodb_append_turn and pollute the scene
        # record used for canon extraction with out-of-fiction chatter.
        turn_id = ""
        if persist_turn:
            turn_id = await self._persist_turn(
                scene_id=scene_id,
                user_input=user_input,
                narrative_text=narrative_text,
                resolution=resolution,
            )

        return {
            "narrative_text": narrative_text,
            "proposals": raw_proposals,
            "turn_id": turn_id,
            "degraded": (
                {"error_class": degraded.info.error_class.value, "message": degraded.user_message}
                if degraded is not None
                else None
            ),
            "minutes_elapsed": minutes_elapsed,
            "suggested_actions": suggested_actions,
        }

    @staticmethod
    def _parse_minutes(raw: str) -> int:
        """Coerce string minutes to int, defaulting to 1 for tiny beats."""
        try:
            val = int(re.sub(r"[^\d]", "", raw))
            return max(1, val)
        except (ValueError, TypeError):
            return 1

    @staticmethod
    def _build_actor_block(actor: dict[str, Any] | None) -> str:
        """Build the ACTOR PROFILE block for the narrator's profile_context.

        [G-4 hallucination guard, 2026-07-23] When the actor's
        identity-bearing fields are all absent (no stats, no inventory,
        no conditions, no personality, no state tags), prepend a
        ``[CHARACTER SHEET IS EMPTY]`` sentinel so the prompt-level rule
        against inventing clan / class / faction / items / stats /
        relationships actually fires. Without the sentinel, the narrator
        has been observed live inventing a clan the player never picked —
        see ``docs/STATUS.md`` [G-4] and
        ``tests/test_narrator_hallucination_guard.py``.

        Returns ``""`` when ``actor`` is None.
        """
        if not actor:
            return ""
        actor_name = actor.get("name", "the character")
        role = actor.get("role", "pc")
        personality = (actor.get("personality") or "").strip()
        state_tags = actor.get("state_tags") or []
        tags = ", ".join(state_tags)
        stats = actor.get("stats")
        inventory = actor.get("inventory")
        conditions = actor.get("conditions")

        actor_block = f"\n\nACTOR PROFILE ({actor_name}):\n- Role: {role}\n"
        if personality:
            actor_block += f"- Personality: {personality}\n"
        if tags:
            actor_block += f"- State: {tags}\n"
        if stats and isinstance(stats, dict):
            stats_str = ", ".join(f"{k}: {v}" for k, v in stats.items())
            actor_block += f"- Stats: {stats_str}\n"
        if inventory and isinstance(inventory, list) and inventory:
            actor_block += f"- Inventory: {', '.join(inventory)}\n"
        if conditions and isinstance(conditions, list) and conditions:
            actor_block += f"- Conditions: {', '.join(conditions)}\n"

        # Empty-sheet detection: every identity-bearing field is empty.
        # Tag the block so the prompt-level 'do not invent' rule fires.
        sheet_empty = (
            not (stats and isinstance(stats, dict) and stats)
            and not (inventory and isinstance(inventory, list) and inventory)
            and not (conditions and isinstance(conditions, list) and conditions)
            and not personality
            and not tags
        )
        if sheet_empty:
            actor_block = (
                "\n\n[CHARACTER SHEET IS EMPTY — do not invent identity facts. "
                "Narrate without assigning clan/class/faction/items/stats/"
                "relationships.]\n" + actor_block
            )
        return actor_block

    async def generate_opening(
        self,
        user_input: str | None,
        context: dict[str, Any],
        game_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        gm_profile: dict[str, Any] | None = None,
        story_premise: str | None = None,
    ) -> str:
        """Generate one-off GM opening prose without persisting turns or proposals.

        ``story_premise`` is the player's own pitch for what this story
        should be about ("heist against a rival Prince", "survival horror,
        no combat") -- a hard steering constraint on content, distinct from
        ``session_tone`` (mood only). See
        CHARACTER_TEMPLATES_AND_GM_CONDITIONING_PLAN.md Q3.
        """
        return await self._generate_narrative_text(
            user_input=user_input,
            resolution=None,
            context=context,
            game_context=game_context,
            session_tone=session_tone,
            gm_profile=gm_profile,
            story_premise=story_premise,
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    # NOTE: Built-in tone profiles have been moved to
    # monitor_agents.utils.tone_resolver.BUILTIN_TONE_PROFILES
    # (single source of truth — DRY).

    async def _generate_once(
        self,
        *,
        user_input: str | None,
        resolution: dict[str, Any] | None,
        context: dict[str, Any],
        game_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        gm_profile: dict[str, Any] | None = None,
        lorebook_context: list[str] | None = None,
        story_state: StoryState | None = None,
        story_premise: str | None = None,
        trimmed: bool = False,
    ) -> tuple[str, list[dict[str, Any]], int, list[dict[str, Any]], dict[str, Any] | None]:
        """Run the DSPy narrator module once. When ``trimmed=True``, drops
        ``lorebook_context``, ``recent_chat``, and ``context_summary`` to make
        the retry path cheaper when a transient failure has already happened.

        Returns ``(narrative_text, proposals, minutes_elapsed, suggested_actions,
        degraded_or_none)``. The 5th element is a non-empty dict when the call
        could not produce real prose (LLMProviderUnavailable raised and
        swallowed, or empty narrative returned). Real provider failures are
        still re-raised as ``LLMProviderUnavailable`` by the inner loop.
        """
        # When trimmed, blank out the fields that the retry should skip so the
        # downstream prompt assembly picks up the cheaper context.
        if trimmed:
            lorebook_context = []
            context = {**context, "recent_chat": [], "context_summary": ""}

        # The explicit story_premise kwarg (opening-time, one-off calls) wins
        # when given; otherwise fall back to the persisted StoryState's own
        # story_premise (ongoing scene turns) so a stated premise keeps
        # steering content turn after turn, not just at the cold open.
        story_premise = story_premise or getattr(story_state, "story_premise", None)

        resolution_summary = self._format_resolution(resolution)

        compact_gc: dict[str, Any] = {}
        system_name = ""
        if game_context:
            try:
                from monitor_agents.game_system import GameSystemRuntime

                compact_gc = GameSystemRuntime(game_context).compact_for_narrator()
                system_name = compact_gc.get("name", "")
            except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _generate_once)
                logger.debug("GameSystemRuntime unavailable, using raw game_context name")
                compact_gc = {"name": game_context.get("name", "")}
                system_name = game_context.get("name", "")

        source_profile = normalize_source_profile(context.get("source_profile", {}))
        tone_context = await self._resolve_tone_context(
            session_tone=session_tone,
            system_name=system_name,
            source_profile=source_profile,
            gm_profile=gm_profile,
        )
        profile_context = build_narrative_profile_context(source_profile)

        # Inject pacing signal (Task 2).
        profile_context += _pace_block(context.get("pacing"))

        # Inject LAST SCENE recap (Task 7) — only on the opening turn.
        profile_context += _opening_recap_block(context.get("opening_recap"))

        # Inject ACTOR PROFILE block. [G-4] empty-sheet sentinel handled by
        # ``Narrator._build_actor_block`` (see hallucination guard). The local
        # ``actor`` is reused below when building the setting_anchor.
        actor = context.get("actor")
        actor_block = self._build_actor_block(actor)
        if actor_block:
            profile_context += actor_block

        # Inject CAST block (Phase 4 Task 1/2): who is who + the agency rule,
        # right next to the actor block it governs. Also forwarded as the
        # dedicated ``cast_context`` signature input below.
        cast_block = _cast_block(context.get("cast"))
        if cast_block:
            profile_context += cast_block

        # Inject NPC state (Task 4 + Phase 4 Tasks 7-9): per-NPC emotion +
        # relationship + voice + intent + recall + known facts.
        profile_context += _npc_state_block(
            context.get("npc_profiles"),
            universe_id=context.get("universe_id")
            or (str(getattr(story_state, "universe_id", "")) if story_state else None),
            player_id=str(actor.get("id")) if isinstance(actor, dict) and actor.get("id") else None,
            npc_memories=context.get("npc_memories"),
            npc_facts=context.get("npc_facts"),
            npc_intents=context.get("npc_intents"),
        )

        # Inject OPEN FORESHADOWING (Task 6).
        profile_context += _foreshadowing_block(
            context.get("scene_foreshadowing_open"),
            turns_count=int(context.get("turns_count") or 0),
        )

        # Inject lorebook entries into profile_context
        lore_to_inject = lorebook_context or context.get("lorebook_context")
        if lore_to_inject:
            profile_context += "\n\nRELEVANT LOREBOOK ENTRIES:\n" + "\n".join(lore_to_inject)

        # Inject story state (Task 2)
        if story_state:
            arc_label = getattr(story_state, "arc_label", "Ongoing")
            tension = getattr(story_state, "tension_score", 0.5)
            threads = getattr(story_state, "active_threads", [])
            threads_str = ", ".join(threads) if threads else "None"

            story_block = (
                f"\n\nSTORY ARC CONTEXT:\n"
                f"- Phase: {arc_label}\n"
                f"- Tension: {tension}/1.0\n"
                f"- Active Threads: {threads_str}\n"
            )
            profile_context += story_block

            # The campaign's ledger: what happened in the scenes before this
            # one. It is rendered on every turn, not only on the opening one.
            profile_context += _story_ledger_block(getattr(story_state, "ledger_entries", None))

        # Inject established facts for continuity (prevents name/setting drift)
        established_facts = context.get("established_facts")
        if established_facts and isinstance(established_facts, list) and established_facts:
            facts_block = "\n\nESTABLISHED FACTS (do not contradict these):\n"
            for fact in established_facts[-20:]:  # cap at 20 most recent
                facts_block += f"- {fact}\n"
            profile_context += facts_block

        # Inject OOC table talk (player questions + GM answers) as background.
        profile_context += _table_talk_block(context.get("ooc_exchanges"))

        # Inject the raw recent chat tail (IC + OOC, labeled).
        profile_context += _recent_chat_block(context.get("recent_chat"))

        # Inject turn context for spatial/situational awareness
        turn_ctx = context.get("turn_context")
        if turn_ctx:
            if isinstance(turn_ctx, dict):
                from monitor_agents.turn_context import TurnContext

                try:
                    tc = TurnContext(**turn_ctx)
                    tc_prompt = tc.to_narrator_prompt()
                    if tc_prompt:
                        profile_context += "\n\nTURN CONTEXT:\n" + tc_prompt
                except Exception:  # noqa: BLE001  # reason: intentional boundary: documented failure tolerance (in _generate_once)
                    # If TurnContext construction fails, inject raw dict
                    profile_context += "\n\nTURN CONTEXT:\n" + json.dumps(turn_ctx, default=str)[:2000]
            elif hasattr(turn_ctx, "to_narrator_prompt"):
                tc_prompt = turn_ctx.to_narrator_prompt()
                if tc_prompt:
                    profile_context += "\n\nTURN CONTEXT:\n" + tc_prompt

        # Build setting anchor: genre + setting + character identity.
        # This locks the genre and setting to prevent drift mid-session.
        setting_parts: list[str] = []
        # A player-stated story premise is the most specific steering signal
        # available -- lead with it, ahead of genre/setting, and reinforce it
        # in the CRITICAL directive below (plan doc Q3: "hard steering
        # constraint on the opening scene's content, not just its mood").
        if story_premise:
            setting_parts.append(f"PLAYER-STATED PREMISE (build this scene around it): {story_premise}")
        genre = ""
        if isinstance(source_profile, dict):
            genre = source_profile.get("genre", "") or source_profile.get("taxonomy", {}).get("genre", "")
            setting_summary = source_profile.get("setting_summary", "") or source_profile.get("description", "")
            if genre:
                setting_parts.append(f"GENRE: {genre.upper()}")
            if setting_summary:
                setting_parts.append(f"SETTING: {setting_summary}")
        if actor:
            actor_name = actor.get("name", "")
            actor_role = actor.get("role", "")
            if actor_name:
                setting_parts.append(f"CHARACTER: {actor_name}")
            if actor_role:
                setting_parts.append(f"ROLE: {actor_role}")
        if system_name:
            setting_parts.append(f"SYSTEM: {system_name}")
        setting_parts.append(
            "CRITICAL: Never change the genre, setting, or character identity mid-session. "
            "Never describe technology as magic or vice versa."
            + (
                " Build this opening around the player-stated premise above, not just its mood."
                if story_premise
                else ""
            )
        )
        # Table agreements (lines and veils) are session-scoped player
        # constraints. We surface them as a hard directive in the setting
        # anchor so the narrator respects them on every turn.
        agreements = context.get("agreements") if isinstance(context, dict) else None
        if isinstance(agreements, dict):
            lines = [str(item).strip() for item in (agreements.get("lines") or []) if str(item).strip()]
            veils = [str(item).strip() for item in (agreements.get("veils") or []) if str(item).strip()]
            if lines:
                lines_listing = "; ".join(lines)
                setting_parts.append(f"TABLE LINES (never depict, introduce, or make central): {lines_listing}.")
            if veils:
                veils_listing = "; ".join(veils)
                setting_parts.append(f"TABLE VEILS (acknowledge but fade to black without detail): {veils_listing}.")
        setting_anchor = " | ".join(setting_parts)

        # Resolve dynamic model role based on dramatic intensity.
        dynamic_role = resolve_dynamic_role(
            "narrator",
            player_action=user_input or "",
            resolution=resolution,
        )

        module_kwargs = {
            "tone_context": tone_context,
            "game_system_context": json.dumps(compact_gc, ensure_ascii=False, default=str),
            "scene_context": json.dumps(context.get("entities", [])[:5], default=str),
            "cast_context": cast_block,
            "profile_context": profile_context,
            "memory_context": json.dumps(context.get("memories", [])[:3], default=str),
            "prior_turns": json.dumps(context.get("turns", [])[-8:], default=str),
            "player_action": user_input or "(scene description)",
            "resolution_summary": resolution_summary,
            "setting_anchor": setting_anchor,
            "context_summary": context.get("context_summary", ""),
            "role": dynamic_role,
        }
        # Resilience: some providers (notably MiniMax) intermittently return a
        # response that the DSPy JSON adapter can't fully parse — e.g. it omits
        # the trailing ``narrative_time_elapsed`` field, which makes DSPy *raise*
        # AdapterParseError and would otherwise crash the whole turn. Try up to
        # twice; on persistent (unrecognized/format) failure degrade gracefully
        # to an empty-but-safe result so the session continues instead of dying.
        #
        # A PROVIDER-LEVEL failure (rate limit, quota exhaustion, auth,
        # misconfiguration) is a different case: retrying won't fix it, and
        # silently returning empty text hides the failure from the player
        # entirely (they just see a blank GM turn). Those are re-raised as
        # LLMProviderUnavailable so the caller can fall back to the GM's
        # draft text (see _reconcile_gm_draft) and/or surface a clear
        # message instead of a blank turn.
        prediction = None
        narrative_text = ""
        last_provider_error: LLMProviderUnavailable | None = None
        for attempt in range(2):
            try:
                prediction = self._narrator_module(**module_kwargs)
                narrative_text = getattr(prediction, "narrative_text", "") or ""
                last_provider_error = None
                if narrative_text.strip():
                    break
                logger.warning("Narrator returned empty narrative_text (attempt %d)", attempt + 1)
            except QuotaExceededError:
                # The acting owner is over their daily model budget: fail the
                # turn visibly (429 / WS error event) instead of degrading.
                raise
            except Exception as exc:  # noqa: BLE001  # reason: falls back to `classify_llm_error(exc)` on failure (in _generate_once)
                info = classify_llm_error(exc)
                if info.error_class == LLMErrorClass.UNKNOWN:
                    # Unrecognized failure shape — almost certainly the DSPy
                    # adapter's own transient JSON-parse hiccup. Keep the
                    # original silent-retry-then-degrade behavior.
                    logger.warning("Narrator parse failed (attempt %d): %s", attempt + 1, exc)
                    prediction = None
                    last_provider_error = None
                else:
                    # A real provider-level failure. Remember it; raise once
                    # the retry budget is exhausted rather than swallowing it.
                    logger.warning(
                        "Narrator LLM call failed (attempt %d, class=%s): %s",
                        attempt + 1,
                        info.error_class.value,
                        exc,
                    )
                    prediction = None
                    last_provider_error = LLMProviderUnavailable(info)
                    if not info.retryable:
                        break

        if last_provider_error is not None:
            raise last_provider_error

        if prediction is None:
            # Empty narrative from both attempts — degraded.
            return narrative_text, [], 1, [], {"error_class": "empty_narrative"}

        # Parse proposed_changes from DSPy output (JSON array string)
        proposals = self._parse_proposed_changes(getattr(prediction, "proposed_changes", "[]"))
        minutes_elapsed = self._parse_minutes(getattr(prediction, "narrative_time_elapsed", "0"))
        suggested_actions = self._parse_suggested_actions(getattr(prediction, "suggested_actions", "[]"))

        # Task 5: dispatch per-NPC emotion writes (background, never raises).
        try:
            raw_emo = getattr(prediction, "npc_emotional_states", "") or "{}"
            emo_dict = json.loads(raw_emo) if isinstance(raw_emo, str) else {}
        except (json.JSONDecodeError, TypeError):
            emo_dict = {}
        if isinstance(emo_dict, dict) and emo_dict:
            ms: Any = type("_MiniState", (), {})()
            ms.universe_id = context.get("universe_id") or (
                str(getattr(story_state, "universe_id", "")) if story_state else None
            )
            ms.npc_profiles = context.get("npc_profiles") or {}
            ms.entity_context = context.get("entities") or []
            try:
                await apply_npc_emotion_updates(ms, emo_dict)
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _generate_once)
                logger.debug("npc emotion dispatch failed: %s", exc)

        if not narrative_text.strip():
            return narrative_text, proposals, minutes_elapsed, suggested_actions, {"error_class": "empty_narrative"}  # type: ignore[return-value]
        return narrative_text, proposals, minutes_elapsed, suggested_actions, None  # type: ignore[return-value]

    async def _generate_narrative_and_proposals(
        self,
        *,
        user_input: str | None,
        resolution: dict[str, Any] | None,
        context: dict[str, Any],
        game_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        gm_profile: dict[str, Any] | None = None,
        lorebook_context: list[str] | None = None,
        story_state: StoryState | None = None,
        story_premise: str | None = None,
    ) -> tuple[str, list[dict[str, Any]], int, list[dict[str, Any]], dict[str, Any] | None]:
        """Public entry: run once; if degraded, retry with trimmed context.

        Returns the non-degraded result when any of the two attempts succeeds.
        When both degrade, returns the second attempt's output with
        ``{"retried": True, ...}`` attached so the caller can tell.
        """
        kwargs: dict[str, Any] = dict(
            user_input=user_input,
            resolution=resolution,
            context=context,
            game_context=game_context,
            session_tone=session_tone,
            gm_profile=gm_profile,
            lorebook_context=lorebook_context,
            story_state=story_state,
            story_premise=story_premise,
        )
        first = await self._generate_once(trimmed=False, **kwargs)
        if first[0].strip() and first[4] is None:
            return first
        retry = await self._generate_once(trimmed=True, **kwargs)
        if retry[0].strip() and retry[4] is None:
            return retry
        # Both degraded: ship the retry result with retried=True.
        narr, props, mins, sugg, deg = retry
        merged = dict(deg or {})
        merged["retried"] = True
        return narr, props, mins, sugg, merged

    async def _generate_narrative_text(
        self,
        *,
        user_input: str | None,
        resolution: dict[str, Any] | None,
        context: dict[str, Any],
        game_context: dict[str, Any] | None = None,
        session_tone: str = "dramatic",
        gm_profile: dict[str, Any] | None = None,
        story_premise: str | None = None,
    ) -> str:
        """Run the DSPy narrator module — returns prose only (for opening narratives)."""
        text, _, _, _, _ = await self._generate_narrative_and_proposals(
            user_input=user_input,
            resolution=resolution,
            context=context,
            game_context=game_context,
            session_tone=session_tone,
            gm_profile=gm_profile,
            story_premise=story_premise,
        )
        return text

    # ------------------------------------------------------------------
    # Path 1 — 3-step reconcile: GM draft + outcome -> polished prose.
    # ------------------------------------------------------------------
    # (Replaces the single-step _refine_gm_draft from Phase A; same external
    # contract: returns (narrative_text, proposals, minutes, suggested).)
    #
    # User-confirmed reading (b): GM = voice / draft / anticipation. Narrator
    # = outcome + polish. The draft anticipates the outcome; the actual
    # outcome may contradict it. A small `dspy.Predict` (CompatCheckModule)
    # judges draft<->outcome compat and dispatches:
    #
    #   COMPATIBLE     -> refine the draft with tone/lorebook (voice wins).
    #   DIVERGES       -> refine, but anchor the prompt to the outcome so
    #                    the polish step reconciles the contradiction.
    #   INCOMPATIBLE   -> drop the draft; regenerate from the outcome
    #                    (the draft would mislead more than help).
    #   NO ROLL        -> there's no outcome to contradict the draft; the
    #                    draft IS the story. Same as COMPATIBLE, no anchor.
    #
    # Empty-draft + LLM-error paths fall back to the legacy _generate path
    # (the same behavior _refine_gm_draft had).

    _OUTCOME_ROLLED_TYPES = {"dice", "contested", "pending_roll"}

    # Resolution types that are pure Q&A — the GM's draft already IS the
    # answer, so a refinement pass adds voice but no new information (L5,
    # docs/architecture/LATENCY_OPTIMIZATION_PLAN.md).
    _SIMPLE_QA_TYPES = frozenset({"oracle", "rag_lookup", "forced_narrative_clarification"})

    @classmethod
    def _skip_simple_turn(cls, resolution: dict[str, Any] | None) -> bool:
        """True when MONITOR_NARRATOR_SKIP_SIMPLE_TURNS=1 and this is a simple
        no-roll Q&A turn whose GM draft can be used verbatim."""
        if os.environ.get("MONITOR_NARRATOR_SKIP_SIMPLE_TURNS", "").strip() not in ("1", "true", "True", "yes"):
            return False
        rtype = (resolution or {}).get("resolution_type")
        return rtype in cls._SIMPLE_QA_TYPES and rtype not in cls._OUTCOME_ROLLED_TYPES

    @staticmethod
    def _outcome_summary(resolution):  # type: ignore[no-untyped-def]
        """One-line factual summary of the resolution for the compat check."""
        if not resolution:
            return "no outcome yet"
        rtype = resolution.get("resolution_type") or "unknown"
        sl = resolution.get("success_level") or "-"
        rb = resolution.get("roll_breakdown") or ""
        fx = resolution.get("effects") or []
        parts = [f"type={rtype}", f"success={sl}"]
        if rb:
            parts.append(f"roll={rb}")
        if fx:
            parts.append("effects=" + ",".join(map(str, fx)))
        return "; ".join(parts)

    @classmethod
    def _settled_outcome(cls, resolution: dict[str, Any] | None) -> str | None:
        """The outcome the narration must show, when the turn settled one.

        Rolled turns carry their graded result. A trivial turn is one the GM
        judged needs no roll because nothing meaningfully opposes it, so it
        succeeds. Narrative, pending and question turns settle nothing here.
        """
        if not resolution:
            return None
        rtype = resolution.get("resolution_type")
        if rtype in cls._OUTCOME_ROLLED_TYPES and resolution.get("success_level") not in (None, "pending"):
            return cls._outcome_summary(resolution)
        if rtype == "trivial":
            return "type=trivial; success=success (no roll: nothing meaningfully opposes the action, so it happens)"
        return None

    _PENDING_ROLL_TYPES = frozenset({"propose_roll", "forced_narrative_pushback"})

    @classmethod
    def _pending_roll(cls, resolution: dict[str, Any] | None) -> str | None:
        """Describe a roll the player has been asked to make, if any.

        Live play (2026-12-01): on a proposed roll the GM draft already told
        the player they "break past him", so the later roll had nothing left
        to decide.
        """
        if not resolution or resolution.get("resolution_type") not in cls._PENDING_ROLL_TYPES:
            return None
        stat = resolution.get("stat") or "the relevant stat"
        target = resolution.get("difficulty_class")
        if target is None:
            return f"{stat} roll"
        if resolution.get("roll_under"):
            return f"{stat} roll, succeeding on {target} or under"
        return f"{stat} roll against DC {target}"

    @staticmethod
    def _normalize_compat(raw):  # type: ignore[no-untyped-def]
        """Coerce a model-emitted compat label to a known value.

        Fail-soft: an unknown / malformed label maps to DIVERGES (the
        safe middle - the outcome anchor will reconcile).
        """
        label = str(raw or "").strip().upper()
        if label == "COMPATIBLE":
            return "COMPATIBLE"
        if label == "INCOMPATIBLE":
            return "INCOMPATIBLE"
        return "DIVERGES"

    async def _reconcile_gm_draft(  # type: ignore[no-untyped-def]
        self,
        *,
        gm_verdict,
        resolution=None,
        context,
        game_context=None,
        session_tone="dramatic",
        gm_profile=None,
        lorebook_context=None,
        story_state=None,
        user_input=None,
    ):
        """Reconcile the GM's pre-roll draft with the outcome into prose.

        Empty draft -> legacy generate. Rolled outcome -> compat check, then
        refine (with anchor when DIVERGES) or regenerate (when INCOMPATIBLE).
        No roll / non-dice turn -> just refine (the draft IS the story).

        Returns: (narrative_text, proposals, minutes_elapsed, suggested_actions)
        """
        if isinstance(gm_verdict, dict):
            from monitor_agents.gm_tools.contracts import GMVerdict

            gm_verdict = GMVerdict.from_dict(gm_verdict)

        # Empty draft: fall back to legacy generation.
        draft_text = getattr(gm_verdict, "narrative_draft", None) or ""
        if not draft_text.strip():
            logger.info("narrator.refine.empty_draft; falling back to legacy _generate path")
            # Keep the turn's resolution: with resolution=None a degraded GM
            # call dropped the dice result and the narration was unanchored.
            return await self._generate_narrative_and_proposals(
                user_input=user_input or getattr(gm_verdict, "reasoning", "") or None,
                resolution=resolution,
                context=context,
                game_context=game_context,
                session_tone=session_tone,
                gm_profile=gm_profile,
                lorebook_context=lorebook_context,
                story_state=story_state,
            )

        # Did a roll actually happen? If so the outcome may contradict
        # the draft -> compat check + possibly anchor. If not, the draft
        # is the only signal -> just refine.
        rtype = (resolution or {}).get("resolution_type")
        a_roll_happened = rtype in self._OUTCOME_ROLLED_TYPES

        # L5 (opt-in): simple Q&A turns skip the refine call entirely and
        # ship the GM's draft verbatim — saves one 5-15s serial LLM call.
        if not a_roll_happened and self._skip_simple_turn(resolution):
            logger.info("narrator.skip_simple_turn type=%s; using gm_draft verbatim", rtype)
            return draft_text, [], 1, [], None

        compat = "COMPATIBLE"  # default for non-rolled turns
        if a_roll_happened:
            outcome_summary = self._outcome_summary(resolution)  # type: ignore[no-untyped-call]
            try:
                pred = self._compat_check(draft=draft_text, outcome_summary=outcome_summary)
                compat = self._normalize_compat(getattr(pred, "verdict", None))  # type: ignore[no-untyped-call]
            except QuotaExceededError:
                raise
            except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _reconcile_gm_draft)
                logger.info(
                    "narrator.reconcile.compat_check_failed (%s); using DIVERGES",
                    exc,
                )
                compat = "DIVERGES"
                info = classify_llm_error(exc)
                await RoleplayErrorRecorder.record(
                    source=RoleplayErrorSource.NARRATOR,
                    category=RoleplayErrorCategory.LLM,
                    message=info.message,
                    fatal=False,
                    llm_error_class=info.error_class.value,
                )

        # Incompatible: drop the draft, regenerate from outcome.
        if compat == "INCOMPATIBLE":
            logger.info("narrator.reconcile.INCOMPATIBLE; regenerating from outcome")
            return await self._generate_narrative_and_proposals(
                user_input=user_input or getattr(gm_verdict, "reasoning", "") or None,
                resolution=resolution,
                context=context,
                game_context=game_context,
                session_tone=session_tone,
                gm_profile=gm_profile,
                lorebook_context=lorebook_context,
                story_state=story_state,
            )

        # Compatible or Diverges: refine, anchoring to the outcome when
        # the roll contradicted the draft (Diverges) so the polish step
        # reconciles. For no-roll + Compatible, no anchor (the draft IS
        # the story).
        resolution_summary = {
            "scene_id": getattr(gm_verdict, "scene_id", None),
            "intent_type": getattr(gm_verdict, "intent_type", None).value  # type: ignore[union-attr]
            if hasattr(getattr(gm_verdict, "intent_type", None), "value")
            else None,
            "action_type": getattr(gm_verdict, "action_type", None).value  # type: ignore[union-attr]
            if hasattr(getattr(gm_verdict, "action_type", None), "value")
            else None,
            "roll_necessity": getattr(gm_verdict, "roll_necessity", None).value  # type: ignore[union-attr]
            if hasattr(getattr(gm_verdict, "roll_necessity", None), "value")
            else None,
            "causality_action": getattr(gm_verdict, "causality_action", None).value  # type: ignore[union-attr]
            if hasattr(getattr(gm_verdict, "causality_action", None), "value")
            else None,
            "subsystem_hint": getattr(gm_verdict, "subsystem_hint", None),
            "success_level": (resolution or {}).get("success_level") or "pending",
            "gm_reasoning": getattr(gm_verdict, "reasoning", ""),
            "gm_draft": draft_text,
            "tool_calls_made": list(getattr(gm_verdict, "tool_calls_made", []) or []),
        }
        if compat == "DIVERGES":
            resolution_summary["outcome_anchor"] = self._outcome_summary(resolution)  # type: ignore[no-untyped-call]
        # The settled outcome travels with every refine, not only when the
        # compat check flags a divergence: live play (2026-12-01) showed a
        # roll-under success and two no-roll successes narrated as failures,
        # because the refine prompt carried neither the outcome nor the draft.
        settled = self._settled_outcome(resolution)
        if settled:
            resolution_summary["outcome"] = settled
        if user_input:
            resolution_summary["player_action"] = str(user_input)
        pending = self._pending_roll(resolution)
        if pending:
            resolution_summary["pending_roll"] = pending

        # NOTE(pre-G-4 lint cleanup): removed dead ``source_profile`` /
        # ``compact_gc`` / ``system_name`` / ``tone_context`` /
        # ``profile_context`` assignments flagged by ``ruff F841`` (this method
        # was resolved-then-discarded before the downstream
        # ``_generate_narrative_text`` extracted the same logic). The legacy
        # resolution now lives only in ``_generate_narrative_and_proposals``.

        degraded: LLMProviderUnavailable | None = None
        try:
            narrative_text = await self._generate_narrative_text(
                user_input=user_input or getattr(gm_verdict, "reasoning", "") or None,
                resolution=resolution_summary,
                context=context,
                game_context=game_context,
                session_tone=session_tone,
                gm_profile=gm_profile,
            )
        except QuotaExceededError:
            raise
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _reconcile_gm_draft)
            logger.warning("narrator.refine.failed; using gm_draft verbatim: %s", exc)
            narrative_text = draft_text
            degraded = (
                exc if isinstance(exc, LLMProviderUnavailable) else LLMProviderUnavailable(classify_llm_error(exc))
            )
            await RoleplayErrorRecorder.record(
                source=RoleplayErrorSource.NARRATOR,
                category=RoleplayErrorCategory.LLM,
                message=degraded.info.message,
                fatal=False,
                llm_error_class=degraded.info.error_class.value,
            )

        proposals = []  # type: ignore[var-annotated]
        minutes_elapsed = 1
        suggested_actions = []  # type: ignore[var-annotated]

        return narrative_text, proposals, minutes_elapsed, suggested_actions, degraded

    # Backward-compat alias: the old name still works for any external caller.
    # New code should call _reconcile_gm_draft directly.
    async def _refine_gm_draft(  # type: ignore[no-untyped-def]
        self,
        *,
        gm_verdict,
        context,
        game_context=None,
        session_tone="dramatic",
        gm_profile=None,
        lorebook_context=None,
        story_state=None,
    ):
        """Deprecated shim - delegates to :meth:`_reconcile_gm_draft`.

        Kept for backward-compat (the Path 1 dispatch in narrate_turn still
        references this name; tests may also import it). When called without
        ``resolution`` (legacy callers), this shim treats the turn as
        no-roll - the draft refines cleanly.
        """
        return await self._reconcile_gm_draft(  # type: ignore[no-untyped-call]
            gm_verdict=gm_verdict,
            resolution=None,
            context=context,
            game_context=game_context,
            session_tone=session_tone,
            gm_profile=gm_profile,
            lorebook_context=lorebook_context,
            story_state=story_state,
        )

    @staticmethod
    def _parse_proposed_changes(raw: str) -> list[dict[str, Any]]:
        """Safely parse the proposed_changes JSON string from DSPy output.

        Accepts: valid JSON array, empty string, None-like values.
        Returns: list of dicts, each with at least change_type and summary.
        """
        if not raw or not raw.strip():
            return []

        text = raw.strip()
        # Strip markdown code fences if present (```json ... ```)
        if text.startswith("```"):
            lines = text.split("\n")
            # Remove first and last lines (fence markers)
            lines = [line for line in lines if not line.strip().startswith("```")]
            text = "\n".join(lines).strip()

        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            # DSPy sometimes wraps the JSON in prose — try to extract the array
            start = text.find("[")
            end = text.rfind("]")
            if start != -1 and end != -1 and end > start:
                try:
                    parsed = json.loads(text[start : end + 1])
                except (json.JSONDecodeError, TypeError):
                    logger.warning(
                        "narrator: JSON parse failed after DSPy prose extraction, returning []",
                        exc_info=True,
                    )
                    return []
            else:
                return []

        if not isinstance(parsed, list):
            return []

        # Validate each entry has the minimum required shape
        valid = [
            {
                "change_type": item.get("change_type", "narrative_implication"),
                "summary": item.get("summary", ""),
                "content": item.get("content", {}),
            }
            for item in parsed
            if isinstance(item, dict)
        ]
        return valid

    @staticmethod
    def _parse_suggested_actions(raw: str) -> list[str]:
        """Parse the suggested_actions JSON array of short strings from DSPy output.

        Tolerant of empty/None, markdown fences, and prose-wrapped JSON (same
        shapes as ``_parse_proposed_changes``). Returns at most 3 trimmed,
        non-empty strings; ``[]`` on any failure so a bad field never breaks a turn.
        """
        if not raw or not raw.strip():
            return []

        text = raw.strip()
        if text.startswith("```"):
            lines = [line for line in text.split("\n") if not line.strip().startswith("```")]
            text = "\n".join(lines).strip()

        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            start = text.find("[")
            end = text.rfind("]")
            if start != -1 and end != -1 and end > start:
                try:
                    parsed = json.loads(text[start : end + 1])
                except (json.JSONDecodeError, TypeError):
                    return []
            else:
                return []

        if not isinstance(parsed, list):
            return []

        actions: list[str] = []
        for item in parsed:
            if isinstance(item, str) and item.strip():
                actions.append(item.strip())
            if len(actions) >= 3:
                break
        return actions

    async def _resolve_tone_context(
        self,
        session_tone: str = "dramatic",
        system_name: str = "",
        source_profile: dict[str, Any] | None = None,
        gm_profile: dict[str, Any] | None = None,
    ) -> str:
        """
        Build the tone_context string injected into the Narrator prompt.

        Resolution order:
          1. GMProfile (if provided) → self._tone_resolver.resolve_from_profile
          2. Legacy session_tone → self._tone_resolver.resolve_from_profile (using fallback_tone)
          3. Append system_name + source_profile hints
        """
        # Step 1: Resolve base tone from GMProfile or legacy tone
        # We now always use the ToneResolver to get the benefit of caching and extensible profiles.
        base = await self._tone_resolver.resolve_from_profile(
            gm_profile,
            fallback_tone=session_tone,
        )

        # Step 2: Append system + source profile hints
        extra_parts: list[str] = []
        if system_name:
            extra_parts.append(f"Setting: {system_name}.")

        profile_tone = build_tone_hints_from_profile(source_profile or {})
        if profile_tone:
            extra_parts.append(profile_tone)

        if extra_parts:
            return base + " " + " ".join(extra_parts)
        return base

    def _format_resolution(self, resolution: dict[str, Any] | None) -> str:
        """Convert a Resolver outcome dict to a summary string for the Narrator prompt."""
        if not resolution:
            return "narrative"
        if "gm_draft" in resolution:
            return self._format_refine_request(resolution)
        res_type = resolution.get("resolution_type", "")
        success = resolution.get("success_level", "unknown")
        stat = resolution.get("stat")
        dc = resolution.get("difficulty_class")
        roll = resolution.get("roll_total")

        # P-18: Oracle resolution summary
        if res_type == "oracle":
            ora = resolution.get("oracle_result", {})
            out = ora.get("outcome", "unknown")
            is_yes = ora.get("is_yes")
            lik = ora.get("likelihood")
            return f"ORACLE RESOLUTION: Result is {out} (Yes: {is_yes}) based on {lik} likelihood. Ground your description in this fixed truth."

        if res_type == "rag_lookup":
            return f"LOOKUP RESULT: Answer the player from this material and do not contradict it.\n{resolution.get('answer', '')}"

        # Propose-roll: GM should invite the player to roll, not narrate an outcome
        if res_type == "propose_roll":
            stat_label = stat or "the relevant stat"
            dc_hint = f" (DC {dc})" if dc else ""
            return f"propose_roll:{stat_label}{dc_hint}"

        # Pure narrative or trivial — no dice context
        if res_type in ("narrative", "trivial", "forced_narrative"):
            return "narrative"

        # Dice outcome already resolved
        parts = [success]
        if roll is not None and stat:
            parts.append(f"Roll: {roll} ({stat})")
        effects = resolution.get("effects", [])
        if effects:
            parts.append(f"Effects: {', '.join(str(e) for e in effects)}")
        return ". ".join(parts)

    @staticmethod
    def _format_refine_request(summary: dict[str, Any]) -> str:
        """Render a reconcile summary (GM draft + settled outcome) for the prompt.

        Before this, the refine call formatted the summary like a resolver
        dict and sent only its success word: the GM draft, the roll and the
        divergence anchor never reached the model.
        """
        lines: list[str] = []
        outcome = summary.get("outcome_anchor") or summary.get("outcome")
        if outcome:
            lines.append(
                "OUTCOME (binding): " + str(outcome) + ". The narration must show exactly this result: "
                "a success succeeds, a partial success succeeds at a cost, a failure fails."
            )
        if summary.get("outcome_anchor"):
            lines.append("The GM draft below was written before the roll and contradicts it: rewrite those parts.")
        pending = summary.get("pending_roll")
        if pending:
            lines.append(
                f"ROLL PENDING: the player is being asked for a {pending}. The result is NOT decided: "
                "do not say whether the action works. Narrate up to the moment of risk and invite the roll; "
                "rewrite any part of the draft below that decides the outcome."
            )
        action = summary.get("player_action")
        if action:
            lines.append(f"PLAYER ACTION: {action}")
        draft = str(summary.get("gm_draft") or "").strip()
        if draft:
            lines.append(
                "GM DRAFT (refine it: keep its voice and details, change only what conflicts with the outcome):\n"
                + draft
            )
        reasoning = str(summary.get("gm_reasoning") or "").strip()
        if reasoning:
            lines.append(f"GM REASONING: {reasoning}")
        if not outcome and summary.get("success_level") not in (None, "pending"):
            lines.append(f"Outcome: {summary.get('success_level')}")
        return "\n".join(lines) or "narrative"

    async def _persist_turn(
        self,
        scene_id: UUID,
        user_input: str | None,
        narrative_text: str,
        resolution: dict[str, Any] | None,
    ) -> str:
        """Write the player + GM exchange to MongoDB via the scene turn tool."""
        if user_input:
            await self.call_tool(
                "mongodb_append_turn",
                {
                    "scene_id": str(scene_id),
                    "params": {
                        "speaker": Speaker.USER.value,
                        "text": user_input,
                    },
                },
            )

        raw_response = await self.call_tool(
            "mongodb_append_turn",
            {
                "scene_id": str(scene_id),
                "params": {
                    "speaker": Speaker.GM.value,
                    # Strip the [Name](entity:anchor|flavor) tags here so
                    # the canonical turn record matches what the player
                    # sees in the chat output. The parser still ran on the
                    # raw narrative_text earlier (feeding entity promotion
                    # via parse_entity_tags); this only cleans the text
                    # that gets persisted + sent to the client.
                    #
                    # Deferred import: scene_support re-exports through
                    # monitor_agents.loops → scene_loop → agent_factory,
                    # which back-references this module. Importing at
                    # function scope breaks the load-time cycle.
                    "text": _strip_entity_tags(narrative_text),
                },
            },
        )

        if isinstance(raw_response, dict):
            parsed = raw_response
        else:
            try:
                parsed = json.loads(raw_response) if raw_response else {}
            except (json.JSONDecodeError, TypeError):
                parsed = {}

        return str(parsed.get("turn_id", str(uuid4())))
