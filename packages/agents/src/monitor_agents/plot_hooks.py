"""
PlotHookAgent — Detects dangling plot threads and suggests narrative hooks.

LAYER: 2 (agents)
IMPORTS FROM: monitor_data (Layer 1), monitor_agents.prompts
CALLED BY: CLI (Layer 3), UI backend

Use Cases: CF-4 (Plot hook suggestions), CF-5 (Contradiction detection)

This agent:
1. Queries Neo4j for open plot threads and unresolved facts
2. Queries MongoDB for recent scene history and turn outcomes
3. Uses LLM reasoning to suggest plot hooks, detect contradictions,
   and generate session prep materials
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from monitor_agents.base import BaseAgent
from monitor_data.schemas.game_systems import EncounterDifficulty

logger = logging.getLogger(__name__)

# neo4j_list_facts refuses a larger page.
_FACT_PAGE = 100


# =============================================================================
# RESPONSE SCHEMAS
# =============================================================================


class PlotHook(BaseModel):
    """A suggested narrative hook for the GM."""

    hook_id: str = Field(default_factory=lambda: str(uuid4()))
    thread_id: str | None = Field(None, description="Related plot thread ID, if any")
    title: str = Field(description="Short title for the hook")
    description: str = Field(description="What the hook involves")
    urgency: str = Field(
        default="medium",
        description="How urgent this hook is: low, medium, high, critical",
    )
    suggested_scene_type: str = Field(
        default="exploration",
        description="Suggested scene type: action, dialogue, exploration, rest, combat, revelation",
    )
    connected_entities: list[str] = Field(
        default_factory=list,
        description="Entity names connected to this hook",
    )
    potential_outcomes: list[str] = Field(
        default_factory=list,
        description="Plausible outcomes if the GM uses this hook",
    )
    connected_threads: list[str] = Field(
        default_factory=list,
        description="Existing thread titles this hook advances",
    )


def _fact_text(fact: dict[str, Any]) -> str:
    """A fact's sentence: ``statement`` in the graph, ``content``/``text`` in older callers."""
    return str(fact.get("statement") or fact.get("content") or fact.get("text") or "")


def _str_id(value: Any) -> str | None:
    return str(value) if value else None


def _known_id(value: str | None, known: set[str]) -> str | None:
    """The id, if it is one of the facts that were shown."""
    clean = str(value or "").strip().removeprefix("fact:")
    return clean if clean in known else None


class Contradiction(BaseModel):
    """A detected contradiction in the canon."""

    fact_a: str = Field(description="First conflicting fact")
    fact_b: str = Field(description="Second conflicting fact")
    severity: str = Field(
        default="medium",
        description="How serious: low (flavor), medium (notable), high (plot-breaking)",
    )
    explanation: str = Field(description="Why these facts contradict")
    suggestion: str = Field(description="How to resolve the contradiction")
    conflict_type: str = Field(
        default="semantic",
        description="semantic | timeline | location | relationship | rule",
    )
    scope: str = Field(default="universe", description="universe | story | scene")
    # Graph facts in conflict: a retcon retires one of them (CF-5).
    fact_a_id: str | None = None
    fact_b_id: str | None = None
    # Events in conflict (timeline checks). They are not facts and cannot be retconned.
    event_a_id: str | None = None
    event_b_id: str | None = None
    suggested_resolutions: list[str] = Field(
        default_factory=lambda: [
            "retcon_older",
            "retcon_newer",
            "apparent_contradiction",
            "explanation_fact",
        ]
    )


class PrepItem(BaseModel):
    """One actionable item in a session-prep checklist."""

    item_id: str = Field(default_factory=lambda: str(uuid4()))
    category: str = Field(default="lore", description="npc | location | combat | lore | hook")
    description: str = Field(description="What the GM should prepare")
    status: str = Field(default="pending", description="pending | ready | skipped")
    generated_content: str | None = None


class PrepItemGenerationResponse(BaseModel):
    """LLM response wrapper for on-demand prep content."""

    content: str = Field(description="Generated prep material for the item")


class SessionPrep(BaseModel):
    """Session preparation materials for the GM."""

    recap: str = Field(description="Brief recap of recent events")
    open_threads: list[str] = Field(default_factory=list, description="Unresolved plot threads")
    hooks: list[PlotHook] = Field(default_factory=list, description="Suggested narrative hooks")
    npc_reminders: list[str] = Field(default_factory=list, description="NPCs the GM should remember")
    world_state_changes: list[str] = Field(default_factory=list, description="Recent changes to the world state")
    checklist: list[PrepItem] = Field(default_factory=list, description="Actionable prep checklist")
    encounter_difficulty: EncounterDifficulty | None = Field(
        default=None,
        description=(
            "How fair the proposed encounter is for this party (CF-13). "
            "None when the party or the proposed opponents carry no numbers."
        ),
    )


class Handout(BaseModel):
    """A player handout generated from world data."""

    title: str = Field(description="Handout title")
    content: str = Field(description="Handout content in markdown format")
    handout_type: str = Field(
        default="letter",
        description="Type of handout: letter, map_note, prophecy, journal_entry, notice, rumor, campaign_summary",
    )
    related_entities: list[str] = Field(default_factory=list, description="Entity names referenced in the handout")
    tone: str = Field(
        default="mysterious",
        description="Tone of the handout: mysterious, urgent, warm, ominous, neutral",
    )
    spoiler_level: str = Field(
        default="safe",
        description="Spoiler level: safe (no secrets), partial (some hints), full (reveals secrets)",
    )


# =============================================================================
# PLOT HOOK AGENT
# =============================================================================


def _threads_of(universe_id: UUID, story_id: UUID | None = None) -> dict[str, Any]:
    """Filter for the plot threads still running in one story, or in one universe."""
    scope = {"story_id": str(story_id)} if story_id else {"universe_id": str(universe_id)}
    return {**scope, "unresolved": True}


class PlotHookAgent(BaseAgent):
    """
    Detects dangling plot threads and suggests narrative hooks.

    Use Cases:
        CF-4: Plot hook suggestions
        CF-5: Contradiction detection
        CF-7: Session prep assistant
    """

    def __init__(
        self,
        agent_type: str = "PlotHookAgent",
        agent_id: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(
            agent_type=agent_type,
            agent_id=agent_id or "plot-hook-agent",
            model=model,
        )

    # ------------------------------------------------------------------
    # CF-4: Plot Hook Suggestions
    # ------------------------------------------------------------------

    async def suggest_hooks(
        self,
        universe_id: UUID,
        story_id: UUID | None = None,
        max_hooks: int = 5,
    ) -> list[PlotHook]:
        """
        Suggest narrative hooks based on open plot threads and recent events.

        Args:
            universe_id: The universe to analyze
            story_id: Optional story to focus on
            max_hooks: Maximum number of hooks to return

        Returns:
            List of PlotHook suggestions
        """
        # 1. Fetch open plot threads from Neo4j
        threads_result = await self.call_tool(
            "neo4j_list_plot_threads",
            {"params": _threads_of(universe_id, story_id)},
        )
        threads = self._parse_result(threads_result, "threads", [])

        # 2. Fetch recent scenes from MongoDB
        scenes_result = await self.call_tool(
            "mongodb_list_scenes",
            {"params": {"universe_id": str(universe_id), "limit": 10}},
        )
        scenes = self._parse_result(scenes_result, "scenes", [])

        # 3. Fetch entities with unresolved state tags
        entities_result = await self.call_tool(
            "neo4j_list_entities",
            {"filters": {"universe_id": str(universe_id), "limit": 20}},
        )
        entities = self._parse_result(entities_result, "entities", [])

        # 4. Build context for LLM
        thread_summaries = []
        for t in threads[:10]:
            thread_summaries.append(
                f"- {t.get('title', 'Untitled')}: {t.get('description', 'No description')} "
                f"[status: {t.get('status', 'unknown')}]"
            )

        scene_summaries = []
        for s in scenes[:5]:
            scene_summaries.append(f"- {s.get('title', 'Untitled scene')}: {s.get('summary', 'No summary')}")

        entity_summaries = []
        for e in entities[:10]:
            tags = e.get("state_tags", [])
            if tags:
                entity_summaries.append(
                    f"- {e.get('name', 'Unknown')} ({e.get('entity_type', 'unknown')}): tags={tags}"
                )

        # 5. Use LLM to generate hooks
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a narrative advisor for a tabletop RPG. "
                    "Given the current state of the story (open threads, recent scenes, "
                    "and entity states), suggest compelling plot hooks that the GM can use "
                    "to drive the narrative forward. Each hook should be specific, actionable, "
                    "and connected to existing story elements. Include potential outcomes and "
                    "the existing thread titles each hook advances."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Open plot threads:\n{chr(10).join(thread_summaries) or 'None'}\n\n"
                    f"Recent scenes:\n{chr(10).join(scene_summaries) or 'None'}\n\n"
                    f"Entities with state:\n{chr(10).join(entity_summaries) or 'None'}\n\n"
                    f"Suggest up to {max_hooks} plot hooks."
                ),
            },
        ]

        try:
            result: PlotHookListResponse = await self.call_llm_structured(
                PlotHookListResponse,
                messages,
                max_tokens=2048,
            )
            canon_names = extract_canon_entity_names(entities)
            grounded = filter_ungrounded_hooks(result.hooks, canon_names, min_grounded=1)
            return grounded[:max_hooks]
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in suggest_hooks)
            logger.warning("LLM hook generation failed, using heuristics", exc_info=True)
            return self._heuristic_hooks(threads, scenes, entities, max_hooks)

    # ------------------------------------------------------------------
    # CF-5: Contradiction Detection
    # ------------------------------------------------------------------

    async def detect_contradictions(
        self,
        universe_id: UUID,
        focus_entity_id: UUID | None = None,
        *,
        scope: str = "universe",
        story_id: UUID | None = None,
        scene_id: UUID | None = None,
    ) -> list[Contradiction]:
        """
        Detect contradictions in the canon for a given universe.

        Args:
            universe_id: The universe to check
            focus_entity_id: Optional entity to focus on
            scope: universe, story, or scene
            story_id: Story scope, when scope='story'
            scene_id: Scene scope, when scope='scene'

        Returns:
            List of detected Contradictions
        """
        # 1. Fetch facts for the universe
        facts: list[dict[str, Any]] = []
        for offset in (0, _FACT_PAGE):
            page = self._parse_result(
                await self.call_tool(
                    "neo4j_list_facts",
                    {"filters": {"universe_id": str(universe_id), "limit": _FACT_PAGE, "offset": offset}},
                ),
                "facts",
                [],
            )
            facts.extend(page)
            if len(page) < _FACT_PAGE:
                break

        # 2. Fetch entity relationships
        entity_summaries = []
        if focus_entity_id:
            entities_result = await self.call_tool(
                "neo4j_get_entity",
                {"entity_id": str(focus_entity_id)},
            )
            entity_data = self._parse_result(entities_result, {}, {})
            if entity_data:
                entity_summaries.append(
                    f"- {entity_data.get('name', 'Unknown')} ({entity_data.get('entity_type', 'unknown')})"
                )
        else:
            entities_result = await self.call_tool(
                "neo4j_list_entities",
                {"filters": {"universe_id": str(universe_id), "limit": 20}},
            )
            entities_list = self._parse_result(entities_result, "entities", [])
            for e in entities_list[:10]:
                entity_summaries.append(f"- {e.get('name', 'Unknown')} ({e.get('entity_type', 'unknown')})")

        # 2b. Events power deterministic timeline checks. This is best-effort
        # and never blocks semantic detection when the tool is unavailable.
        events: list[dict[str, Any]] = []
        try:
            events_result = await self.call_tool(
                "neo4j_list_events",
                {"filters": {"universe_id": str(universe_id), "limit": 100}},
            )
            events = self._parse_result(events_result, "events", [])
        except Exception:  # noqa: BLE001  # reason: timeline checks are additive (in detect_contradictions)
            events = []

        # 3. Build fact list for contradiction analysis
        # Facts carry their text in ``statement``; reading ``content`` sent the
        # model a list of "No content" lines. Each line carries its id so a
        # resolution can retcon the very fact that loses (CF-5).
        shown = facts[:30]
        fact_list = [
            f"- [fact:{f.get('id', '?')}] [{f.get('canon_level', 'unknown')}] {_fact_text(f) or 'No content'}"
            for f in shown
        ]
        shown_ids = {str(f.get("id")) for f in shown if f.get("id")}

        # 4. Use LLM to detect contradictions
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a canon consistency checker for a tabletop RPG. "
                    "Analyze the following facts and identify any contradictions "
                    "(statements that cannot both be true). Classify each conflict as "
                    "semantic, timeline, location, relationship, or rule. Rate severity as: "
                    "low (flavor inconsistency), medium (notable contradiction), "
                    "high (plot-breaking contradiction). Each fact starts with its id, as "
                    "[fact:ID]. Copy the two statements into fact_a and fact_b, and their IDs "
                    "(without 'fact:') into fact_a_id and fact_b_id."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Scope: {scope}\n"
                    f"Facts in this scope:\n{chr(10).join(fact_list) or 'No facts found'}\n\n"
                    f"Entities:\n{chr(10).join(entity_summaries) or 'No entities found'}\n\n"
                    "Identify any contradictions."
                ),
            },
        ]

        try:
            result: ContradictionListResponse = await self.call_llm_structured(
                ContradictionListResponse,
                messages,
                max_tokens=2048,
            )
            return [
                *self._timeline_contradictions(events, scope=scope),
                *[
                    contradiction.model_copy(
                        update={
                            "scope": scope,
                            # An id the model made up must not point a retcon at the wrong fact.
                            "fact_a_id": _known_id(contradiction.fact_a_id, shown_ids),
                            "fact_b_id": _known_id(contradiction.fact_b_id, shown_ids),
                        }
                    )
                    for contradiction in result.contradictions
                ],
            ]
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in detect_contradictions)
            logger.warning("LLM contradiction detection failed", exc_info=True)
            return [
                *self._timeline_contradictions(events, scope=scope),
                *self._heuristic_contradictions(facts, scope=scope),
            ]

    # ------------------------------------------------------------------
    # CF-7: Session Prep
    # ------------------------------------------------------------------

    async def generate_session_prep(
        self,
        universe_id: UUID,
        story_id: UUID,
        session_number: int | None = None,
    ) -> SessionPrep:
        """
        Generate session preparation materials for the GM.

        Args:
            universe_id: The universe
            story_id: The story/campaign
            session_number: Optional session number for context

        Returns:
            SessionPrep with recap, hooks, NPC reminders, and world state changes
        """
        # 1. Fetch recent scenes
        scenes_result = await self.call_tool(
            "mongodb_list_scenes",
            {"params": {"story_id": str(story_id), "limit": 5}},
        )
        scenes = self._parse_result(scenes_result, "scenes", [])

        # 2. Fetch open threads
        threads_result = await self.call_tool(
            "neo4j_list_plot_threads",
            {"params": _threads_of(universe_id, story_id)},
        )
        threads = self._parse_result(threads_result, "threads", [])

        # 3. Fetch hooks
        hooks = await self.suggest_hooks(universe_id, story_id, max_hooks=3)

        # 4. Build recap from recent scenes
        recap_parts = []
        for s in scenes[:3]:
            title = s.get("title", "Untitled")
            summary = s.get("summary", "No summary available")
            recap_parts.append(f"{title}: {summary}")

        recap = "\n".join(recap_parts) if recap_parts else "No recent scenes found."

        # 5. Extract NPC reminders from entities
        npc_reminders: list[str] = []
        for t in threads[:5]:
            involved = t.get("involved_entities", [])
            if isinstance(involved, list):
                npc_reminders.extend(str(e) for e in involved[:2])

        # 6. Get world state changes from recent facts
        facts_result = await self.call_tool(
            "neo4j_list_facts",
            {"filters": {"universe_id": str(universe_id), "limit": 10}},
        )
        facts = self._parse_result(facts_result, "facts", [])
        world_changes = [
            f.get("statement") or f.get("content", "") for f in facts[:5] if f.get("canon_level") in ("canon", "established")
        ]

        checklist = [PrepItem(category="npc", description=f"Review NPC: {npc}") for npc in list(set(npc_reminders))[:3]]
        checklist.extend(PrepItem(category="hook", description=f"Prepare hook: {hook.title}") for hook in hooks[:3])
        checklist.extend(
            PrepItem(category="lore", description=f"Review change: {change}") for change in world_changes[:3]
        )

        return SessionPrep(
            recap=recap,
            open_threads=[t.get("title", "Untitled") for t in threads[:5]],
            hooks=hooks,
            npc_reminders=list(set(npc_reminders))[:5],
            world_state_changes=world_changes,
            checklist=checklist,
            encounter_difficulty=await self._estimate_encounter(universe_id, story_id, hooks),
        )

    async def _estimate_encounter(
        self,
        universe_id: UUID,
        story_id: UUID | None,
        hooks: list[PlotHook],
    ) -> EncounterDifficulty | None:
        """Rate the encounter a combat hook proposes (CF-13).

        Only combat hooks propose a fight; when tonight's prep suggests no
        fight, there is nothing to rate and the estimate stays absent.
        """
        foes: list[str] = []
        for hook in hooks:
            if hook.suggested_scene_type != "combat":
                continue
            for name in hook.connected_entities:
                cleaned = str(name).strip()
                if cleaned and cleaned not in foes:
                    foes.append(cleaned)
        if not foes:
            return None

        from monitor_agents.encounter_difficulty import EncounterDifficultyAgent

        try:
            estimate = await EncounterDifficultyAgent().estimate_for_story(
                universe_id=universe_id,
                story_id=story_id,
                foe_names=foes,
            )
        except Exception as exc:  # noqa: BLE001  # reason: the estimate is enrichment; the prep must still come back
            logger.warning("Encounter difficulty estimate failed: %s", exc)
            return None
        if not estimate.rated:
            return None
        return estimate.to_report()

    async def generate_prep_item(
        self,
        universe_id: UUID,
        story_id: UUID,
        category: str,
        description: str,
    ) -> str:
        """Generate missing content for one session-prep checklist item."""
        messages = [
            {
                "role": "system",
                "content": (
                    "You are a tabletop GM prep assistant. Generate concise, usable "
                    "prep material for one checklist item. Keep it grounded in the "
                    "requested category and description; do not invent canon facts."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Universe: {universe_id}\nStory: {story_id}\n"
                    f"Category: {category}\nItem: {description}\n"
                    "Return the generated content only."
                ),
            },
        ]
        try:
            result: PrepItemGenerationResponse = await self.call_llm_structured(
                PrepItemGenerationResponse,
                messages,
                max_tokens=800,
            )
            return result.content.strip()
        except Exception:  # noqa: BLE001  # reason: prep generation degrades to a useful placeholder (in generate_prep_item)
            logger.warning("Prep item generation failed", exc_info=True)
            return f"{description} — prepare this item before the next session."

    # ------------------------------------------------------------------
    # CF-6: Player Handouts
    # ------------------------------------------------------------------

    async def generate_handout(
        self,
        universe_id: UUID,
        handout_type: str = "letter",
        focus_entity_id: UUID | None = None,
        tone: str = "mysterious",
        spoiler_level: str = "safe",
        story_id: UUID | None = None,
    ) -> Handout:
        """
        Generate a player handout from world data.

        Creates an in-world document (letter, map note, prophecy, journal entry,
        notice, rumor, or campaign_summary) that can be given to players as a
        physical or digital handout. The "campaign_summary" type is anchored on
        the story's persisted CF-12 arc recap ("campaign so far").

        Args:
            universe_id: The universe to draw from
            handout_type: Type of handout to generate
            focus_entity_id: Optional entity to center the handout around
            tone: Desired tone of the handout
            spoiler_level: How much secret information to include
            story_id: Optional story for campaign_summary handouts (defaults to
                the universe's most recent story)

        Returns:
            Handout with title, content, and metadata
        """
        # 1. Fetch relevant entities
        entity_summaries = []
        if focus_entity_id:
            entity_result = await self.call_tool(
                "neo4j_get_entity",
                {"entity_id": str(focus_entity_id)},
            )
            entity_data = self._parse_result(entity_result, {}, {})
            if entity_data:
                entity_summaries.append(
                    f"- {entity_data.get('name', 'Unknown')} "
                    f"({entity_data.get('entity_type', 'unknown')}): "
                    f"{entity_data.get('description', 'No description')}"
                )
        else:
            entities_result = await self.call_tool(
                "neo4j_list_entities",
                {"filters": {"universe_id": str(universe_id), "limit": 10}},
            )
            entities = self._parse_result(entities_result, "entities", [])
            for e in entities[:8]:
                entity_summaries.append(f"- {e.get('name', 'Unknown')} ({e.get('entity_type', 'unknown')})")

        # 2. Fetch relevant facts
        facts_result = await self.call_tool(
            "neo4j_list_facts",
            {"filters": {"universe_id": str(universe_id), "limit": 15}},
        )
        facts = self._parse_result(facts_result, "facts", [])

        fact_list = []
        for f in facts[:10]:
            canon = f.get("canon_level", "unknown")
            content = f.get("statement") or f.get("content", "")
            # Filter by spoiler level
            if spoiler_level == "safe" and canon in ("secret", "hidden"):
                continue
            fact_list.append(f"- [{canon}] {content}")

        # 3. Fetch open threads for narrative hooks
        threads_result = await self.call_tool(
            "neo4j_list_plot_threads",
            {"params": _threads_of(universe_id, story_id)},
        )
        threads = self._parse_result(threads_result, "threads", [])
        thread_summaries = [f"- {t.get('title', 'Untitled')}: {t.get('description', '')}" for t in threads[:5]]

        # 3b. CF-12: a campaign_summary handout is anchored on the story's
        # persisted arc recap (the "campaign so far" document).
        campaign_recap_md = ""
        if handout_type == "campaign_summary":
            campaign_recap_md = await self._persisted_arc_recap(universe_id, story_id)

        # 4. Use LLM to generate handout
        handout_type_descriptions = {
            "letter": "a personal letter from one character to another",
            "map_note": "a note or annotation found on a map or scroll",
            "prophecy": "a cryptic prophecy or omen",
            "journal_entry": "a diary or journal entry from a character",
            "notice": "a public notice, poster, or announcement",
            "rumor": "a piece of hearsay or tavern gossip",
            "campaign_summary": (
                "a campaign summary ('the story so far') handout recapping the whole "
                "arc so far for players who are catching up"
            ),
        }
        type_desc = handout_type_descriptions.get(handout_type, "a document")

        campaign_section = ""
        if handout_type == "campaign_summary":
            campaign_section = (
                "Campaign so far (persisted arc recap, CF-12):\n"
                f"{campaign_recap_md or 'None persisted yet'}\n\n"
            )

        messages = [
            {
                "role": "system",
                "content": (
                    "You are a creative writer for a tabletop RPG. "
                    "Generate an immersive in-world handout that the GM can give to players. "
                    "The handout should feel authentic, be written in-character, and "
                    "provide useful narrative information without breaking immersion. "
                    "Write the content in markdown format."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Generate {type_desc} for the players.\n\n"
                    f"{campaign_section}"
                    f"Entities in the world:\n{chr(10).join(entity_summaries) or 'None'}\n\n"
                    f"Known facts:\n{chr(10).join(fact_list) or 'None'}\n\n"
                    f"Open plot threads:\n{chr(10).join(thread_summaries) or 'None'}\n\n"
                    f"Handout type: {handout_type}\n"
                    f"Tone: {tone}\n"
                    f"Spoiler level: {spoiler_level}\n\n"
                    "Create a compelling handout."
                ),
            },
        ]

        try:
            result: HandoutListResponse = await self.call_llm_structured(
                HandoutListResponse,
                messages,
                max_tokens=2048,
            )
            if result.handouts:
                return result.handouts[0]
        except Exception:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in generate_handout)
            logger.warning("LLM handout generation failed, using template", exc_info=True)

        return self._template_handout(handout_type, tone, spoiler_level, entity_summaries, fact_list)

    async def _persisted_arc_recap(self, universe_id: UUID, story_id: UUID | None) -> str:
        """Fetch the persisted CF-12 arc recap markdown for a story ('' when none).

        When no story_id is given, falls back to the universe's most recently
        created story.
        """
        sid = story_id
        if sid is None:
            stories_result = await self.call_tool(
                "neo4j_list_stories",
                {"params": {"universe_id": str(universe_id), "limit": 1, "sort_by": "created_at", "sort_order": "desc"}},
            )
            stories = self._parse_result(stories_result, "stories", [])
            if not stories:
                return ""
            try:
                sid = UUID(str(stories[0].get("id")))
            except (ValueError, TypeError, AttributeError):
                return ""
        try:
            recap_result = await self.call_tool("mongodb_get_arc_recap", {"story_id": str(sid)})
        except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _persisted_arc_recap)
            logger.warning("Arc recap lookup failed for story %s: %s", sid, exc)
            return ""
        recap = self._parse_result(recap_result, {}, {})
        if not isinstance(recap, dict):
            return ""
        return str(recap.get("recap_markdown") or "")

    # ------------------------------------------------------------------
    # BaseAgent compliance
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Implemented for BaseAgent compliance; usually called via specific methods."""
        pass

    # ------------------------------------------------------------------
    # HEURISTIC FALLBACKS (when LLM is unavailable)
    # ------------------------------------------------------------------

    def _heuristic_hooks(
        self,
        threads: list[dict[str, Any]],
        scenes: list[dict[str, Any]],
        entities: list[dict[str, Any]],
        max_hooks: int,
    ) -> list[PlotHook]:
        """Generate hooks from heuristics when LLM is unavailable."""
        hooks = []

        # Open threads become hooks
        for t in threads[:max_hooks]:
            hooks.append(
                PlotHook(
                    thread_id=t.get("thread_id", t.get("id")),
                    title=f"Thread: {t.get('title', 'Untitled')}",
                    description=t.get("description", "An unresolved plot thread."),
                    urgency="high",
                    suggested_scene_type="revelation",
                    connected_entities=t.get("involved_entities", []),
                )
            )

        # Entities with state tags suggest hooks
        for e in entities[: max_hooks - len(hooks)]:
            tags = e.get("state_tags", [])
            if tags:
                hooks.append(
                    PlotHook(
                        title=f"State: {e.get('name', 'Unknown')}",
                        description=(
                            f"{e.get('name', 'Unknown')} has states: {', '.join(tags)}. "
                            "Consider how these affect the story."
                        ),
                        urgency="medium",
                        suggested_scene_type="dialogue",
                        connected_entities=[e.get("name", "")],
                    )
                )

        return hooks[:max_hooks]

    def _timeline_contradictions(
        self,
        events: list[dict[str, Any]],
        scope: str = "universe",
    ) -> list[Contradiction]:
        """Detect deterministic event-timeline impossibilities (CF-5)."""
        contradictions: list[Contradiction] = []
        by_id = {str(event.get("id")): event for event in events if event.get("id")}
        for event in events:
            event_id = str(event.get("id") or "")
            start = event.get("start_time")
            end = event.get("end_time")
            if start and end and str(end) < str(start):
                contradictions.append(
                    Contradiction(
                        fact_a=f"{event.get('title', event_id)} starts at {start}",
                        fact_b=f"{event.get('title', event_id)} ends at {end}",
                        severity="high",
                        explanation="An event cannot end before it starts.",
                        suggestion="Correct the event timing or retcon the event.",
                        conflict_type="timeline",
                        scope=scope,
                        event_a_id=event_id or None,
                        event_b_id=event_id or None,
                    )
                )
            for later_id in event.get("timeline_before") or []:
                later = by_id.get(str(later_id))
                if later and event_id in {str(x) for x in (later.get("timeline_before") or [])}:
                    contradictions.append(
                        Contradiction(
                            fact_a=f"{event.get('title', event_id)} is before {later.get('title', later_id)}",
                            fact_b=f"{later.get('title', later_id)} is before {event.get('title', event_id)}",
                            severity="high",
                            explanation="The event timeline contains a before/after cycle.",
                            suggestion="Remove one of the conflicting timeline edges.",
                            conflict_type="timeline",
                            scope=scope,
                            event_a_id=event_id or None,
                            event_b_id=str(later_id),
                        )
                    )
        return contradictions[:10]

    def _heuristic_contradictions(
        self,
        facts: list[dict[str, Any]],
        scope: str = "universe",
    ) -> list[Contradiction]:
        """Detect contradictions using simple heuristics.

        Patterns detected:
        - Negation: "X is alive" vs "X is not alive"
        - Status antonyms: alive/dead, married/single, free/captive,
          ally/enemy, friend/foe, present/absent
        - Location: "X is in <place>" vs "X is in <different place>"
        - Identity: "X is <role>" vs "X is <different role>"
        """
        import re as _re_loc

        contradictions: list[Contradiction] = []

        # Status antonyms (deeper detection beyond simple negation)
        status_antonym_pairs = [
            ("alive", "dead"),
            ("living", "dead"),
            ("married", "single"),
            ("free", "captive"),
            ("free", "imprisoned"),
            ("ally", "enemy"),
            ("friend", "foe"),
            ("present", "absent"),
            ("well", "sick"),
            ("healthy", "sick"),
            ("awake", "asleep"),
        ]

        # Group facts by entity
        entity_facts: dict[str, list[dict[str, Any]]] = {}
        for f in facts:
            entity_ids = f.get("entity_ids") or [f.get("entity_id", f.get("source_id", ""))]
            for entity_id in entity_ids:
                if entity_id:
                    entity_facts.setdefault(str(entity_id), []).append(f)

        for entity_id, entity_fact_list in entity_facts.items():
            if len(entity_fact_list) < 2:
                continue
            for i, fa in enumerate(entity_fact_list):
                for fb in entity_fact_list[i + 1 :]:
                    text_a = _fact_text(fa)
                    text_b = _fact_text(fb)
                    ids = {"fact_a_id": _str_id(fa.get("id")), "fact_b_id": _str_id(fb.get("id"))}
                    content_a = text_a.lower()
                    content_b = text_b.lower()

                    # Pattern 1: negation
                    negation_words = ["not ", "never ", "no ", "isn't ", "doesn't "]
                    is_negation = False
                    for neg in negation_words:
                        if neg in content_a and neg.replace(" ", "") not in content_b:
                            if any(word in content_b for word in content_a.split()[:3]):
                                is_negation = True
                                break
                    if is_negation:
                        contradictions.append(
                            Contradiction(
                                fact_a=text_a,
                                fact_b=text_b,
                                severity="medium",
                                explanation="Negation-based contradiction detected.",
                                suggestion=("Review both facts and determine which is canonical."),
                                conflict_type="semantic",
                                scope=scope,
                                **ids,
                            )
                        )
                        continue

                    # Pattern 2: status antonyms
                    for word_a, word_b in status_antonym_pairs:
                        if word_a in content_a and word_b in content_b:
                            contradictions.append(
                                Contradiction(
                                    fact_a=text_a,
                                    fact_b=text_b,
                                    severity="high",
                                    explanation=(f"Status contradiction: '{word_a}' vs '{word_b}'."),
                                    suggestion=(f"Resolve the {word_a}/{word_b} conflict for this entity."),
                                    conflict_type="semantic",
                                    scope=scope,
                                    **ids,
                                )
                            )
                            break

                    # Pattern 3: location conflict ("X is in/at <Place>")
                    loc_re = _re_loc.compile(
                        r"\b(?:is|in|at|lives? in|located in|found in)\s+"
                        r"([A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)*)"
                    )
                    locs_a = loc_re.findall(text_a)
                    locs_b = loc_re.findall(text_b)
                    if locs_a and locs_b:
                        set_a = {loc.lower() for loc in locs_a}
                        set_b = {loc.lower() for loc in locs_b}
                        if set_a and set_b and not (set_a & set_b):
                            contradictions.append(
                                Contradiction(
                                    fact_a=text_a,
                                    fact_b=text_b,
                                    severity="medium",
                                    explanation=(f"Location contradiction: {locs_a} vs {locs_b}."),
                                    suggestion=("Determine where this entity currently is."),
                                    conflict_type="location",
                                    scope=scope,
                                    **ids,
                                )
                            )

        return contradictions[:10]

    def _template_handout(
        self,
        handout_type: str,
        tone: str,
        spoiler_level: str,
        entity_summaries: list[str],
        fact_list: list[str],
    ) -> Handout:
        """Generate a handout from templates when LLM is unavailable."""
        templates: dict[str, str] = {
            "letter": ("# A Letter Found\n\nTo whoever finds this,\n\n{content}\n\n— Written in haste"),
            "map_note": ("# Map Annotation\n\nA note scrawled in the margin of a map:\n\n{content}"),
            "prophecy": ('# An Ancient Prophecy\n\n*"{content}"*\n\n— Inscribed on weathered stone'),
            "journal_entry": ("# Journal Entry\n\n{content}\n\n— The journal ends here"),
            "notice": ("# Public Notice\n\n{content}\n\n— Posted for all to see"),
            "rumor": ('# Tavern Gossip\n\n*"{content}"*\n\n— Overheard at the inn'),
            "campaign_summary": ("# The Story So Far\n\n{content}\n\n— A recap of the campaign to date"),
        }

        # Build content from available facts and entities
        content_parts = []
        if entity_summaries:
            content_parts.append("Regarding: " + "; ".join(entity_summaries[:3]))
        if fact_list:
            content_parts.append(fact_list[0].lstrip("- ") if fact_list else "Whispers of something yet to come.")

        content = "\n\n".join(content_parts) if content_parts else "The world holds many secrets yet to be discovered."
        template = templates.get(handout_type, templates["letter"])

        return Handout(
            title=f"Handout: {handout_type.replace('_', ' ').title()}",
            content=template.format(content=content),
            handout_type=handout_type,
            related_entities=[s.split("(")[0].strip().lstrip("- ") for s in entity_summaries[:3]],
            tone=tone,
            spoiler_level=spoiler_level,
        )

    # ------------------------------------------------------------------
    # HELPERS
    # ------------------------------------------------------------------

    def _parse_result(self, result: Any, key: str | dict[str, Any], default: Any) -> Any:
        """Parse MCP tool result, handling JSON strings and dicts."""
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except (json.JSONDecodeError, TypeError):
                return default
        if isinstance(result, dict):
            if isinstance(key, str):
                return result.get(key, default)
            return result
        # Some tools, such as neo4j_list_facts, return the list itself.
        return result if isinstance(result, list) and isinstance(key, str) else default


# =============================================================================
# RESPONSE WRAPPER SCHEMAS (for LLM structured output)
# =============================================================================


class PlotHookListResponse(BaseModel):
    """LLM response wrapper for plot hook suggestions."""

    hooks: list[PlotHook] = Field(default_factory=list)


class ContradictionListResponse(BaseModel):
    """LLM response wrapper for contradiction detection."""

    contradictions: list[Contradiction] = Field(default_factory=list)


class HandoutListResponse(BaseModel):
    """LLM response wrapper for handout generation."""

    handouts: list[Handout] = Field(default_factory=list)


# =============================================================================
# HOOK QUALITY GROUNDING (CF-4 enhancement)
# =============================================================================


def extract_canon_entity_names(entities: list[dict[str, Any]]) -> list[str]:
    """Extract canonical entity names from a list of entity dicts.

    Used to ground generated hooks to real entities from the scene/world
    so hooks are concrete rather than generic.

    Args:
        entities: List of entity dicts (from Neo4j)

    Returns:
        List of entity names, deduped, lowercased for matching
    """
    names: list[str] = []
    seen: set[str] = set()
    for e in entities:
        name = e.get("name")
        if not name:
            continue
        lowered = str(name).strip().lower()
        if lowered and lowered not in seen:
            seen.add(lowered)
            names.append(str(name).strip())
    return names


def _normalize_text(text: str) -> str:
    """Lowercase and strip non-alphanumeric chars (except spaces).

    Used for fuzzy matching entity names against hook text so that
    "Aldric's Quest" still matches canon entity "Aldric the Bold".
    """
    return "".join(c if c.isalnum() or c.isspace() else " " for c in text.lower())


def hook_is_grounded(hook: PlotHook, canon_entity_names: list[str]) -> bool:
    """Check whether a hook references at least one canon entity.

    The hook is grounded if:
    - Any name in canon_entity_names matches (tokenized) in hook.title, OR
    - Any name appears in hook.connected_entities, OR
    - canon_entity_names is empty (no canon available, accept hook as-is)

    Matching is normalized (apostrophes/punctuation treated as spaces)
    and token-based so that "Aldric" matches both "Aldric the Bold" and
    "Aldric's Quest".

    Args:
        hook: The hook to validate
        canon_entity_names: Lowercased list of known entity names

    Returns:
        True if hook is grounded to the canon, False otherwise
    """
    if not canon_entity_names:
        # No canon to ground against — accept
        return True

    # Check connected_entities field directly (exact name match allowed)
    for ce in hook.connected_entities:
        if any(ce.lower() == name.lower() for name in canon_entity_names):
            return True

    # Tokenize title and canon names; match if any canon token appears in title
    title_tokens = set(_normalize_text(hook.title).split())
    for canon_name in canon_entity_names:
        canon_tokens = [t for t in _normalize_text(canon_name).split() if t]
        if not canon_tokens:
            continue
        if any(token in title_tokens for token in canon_tokens):
            return True
    return False


def filter_ungrounded_hooks(
    hooks: list[PlotHook],
    canon_entity_names: list[str],
    min_grounded: int = 1,
) -> list[PlotHook]:
    """Filter a list of hooks to keep only those grounded to canon entities.

    If the filtered result would be smaller than min_grounded, this returns
    the original list (we never want zero hooks when canon is known).

    Args:
        hooks: Candidate hooks
        canon_entity_names: Lowercased list of canon entity names
        min_grounded: Minimum number of grounded hooks to keep

    Returns:
        Filtered list of hooks grounded to canon (or all hooks if filtering
        would drop below min_grounded)
    """
    if not canon_entity_names:
        return hooks
    grounded = [h for h in hooks if hook_is_grounded(h, canon_entity_names)]
    if len(grounded) < min_grounded:
        # Not enough grounded hooks — return originals and let downstream handle
        return hooks
    return grounded
