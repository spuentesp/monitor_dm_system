"""
Simulacrum Agent — resolves off-screen world movement and faction agency.

This agent implements the "Simulacrum Council" logic, using multiple DSPy
modules (Opportunist, Realist, Reconciler) to decide how the world
advances between scenes.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from uuid import UUID

import dspy
from monitor_data.schemas.llm_config import ModelRole

from monitor_agents.base import BaseAgent
from monitor_agents.dspy_runtime import dspy_context_for
from monitor_agents.simulacrum.simulacrum import (
    CouncilReconcilerSignature,
    OpportunistSimulacrumSignature,
    RealistSimulacrumSignature,
)
from monitor_agents.utils.world_language import world_language
from monitor_agents.utils.world_now import describe_world

logger = logging.getLogger(__name__)

# Councils that run at once: each makes three model calls in its own thread.
_COUNCILS_AT_ONCE = 4


class SimulacrumAgent(BaseAgent):
    """
    Manages the background simulation of the world.
    """

    def __init__(self, agent_id: str = "simulacrum-1") -> None:
        super().__init__(agent_type="Simulacrum", agent_id=agent_id)
        self._opportunist = dspy.ChainOfThought(OpportunistSimulacrumSignature)
        self._realist = dspy.ChainOfThought(RealistSimulacrumSignature)
        self._reconciler = dspy.ChainOfThought(CouncilReconcilerSignature)

    async def run(self) -> None:
        pass

    async def run_world_tick(
        self,
        universe_id: UUID,
        current_time: datetime,
        recent_high_impact_events: list[dict[str, Any]],
        world_tone: str = "dramatic",
    ) -> list[dict[str, Any]]:
        """
        Processes one simulation tick for the entire world.

        Fetches active Agendas and runs the Simulacrum Council to advance them.
        """
        import anyio

        # 1. Fetch active agendas from Neo4j
        agendas = await self.call_tool("neo4j_list_agendas", {"universe_id": str(universe_id), "status": "active"})

        # What a player's character does is the player's to say.
        agendas = [a for a in agendas or [] if not a.get("is_player")]

        if not agendas:
            logger.info(f"No active agendas found for universe {universe_id}. Simulation skipped.")
            return []

        world = await self.call_tool("neo4j_world_now", {"universe_id": str(universe_id)})
        rows = [row for row in (world if isinstance(world, list) else []) if isinstance(row, dict) and row.get("name")]
        world_state = describe_world(rows) or "unknown"

        language = await world_language(universe_id)
        events_str = json.dumps(recent_high_impact_events, indent=2, default=str)
        time_str = current_time.isoformat()

        def _council_for(agenda: dict[str, Any]) -> list[dict[str, Any]]:
            """The council's moves for one agenda (opportunist, realist, reconciler)."""
            all_proposals: list[dict[str, Any]] = []
            with dspy_context_for("simulacrum", ModelRole.HEAVY):
                agenda_id = agenda.get("id")
                agenda_title = agenda.get("title", "Unknown Agenda")
                owner_name = agenda.get("owner_name", "Unknown Faction")

                # Full context for the AI
                agenda_context = json.dumps(
                    {
                        "title": agenda_title,
                        "description": agenda.get("description"),
                        "type": agenda.get("agenda_type"),
                        "current_segments": agenda.get("current_segments"),
                        "total_segments": agenda.get("total_segments"),
                    },
                    default=str,
                )

                try:
                    # 1-2. The Opportunist and the Realist do not read each
                    # other: they propose side by side (M-36).
                    proposal_inputs = {
                        "current_time": time_str,
                        "high_impact_events": events_str,
                        "faction_name": owner_name,
                        "faction_agenda": agenda_context,
                        "world_state": world_state,
                        "language": language,
                    }

                    def _propose(member: Any) -> Any:
                        # Each thread opens its own model context.
                        with dspy_context_for("simulacrum", ModelRole.HEAVY):
                            return member(**proposal_inputs)

                    with ThreadPoolExecutor(max_workers=2) as pool:
                        opp_future = pool.submit(_propose, self._opportunist)
                        real_future = pool.submit(_propose, self._realist)
                        opp_res, real_res = opp_future.result(), real_future.result()

                    # 3. Reconcile
                    final_res = self._reconciler(
                        faction_name=owner_name,
                        world_state=world_state,
                        opportunist_move=opp_res.proposed_move,
                        realist_move=real_res.proposed_move,
                        world_tone=world_tone,
                        language=language,
                    )

                    # 4. Create specialized clock-advance proposal
                    if final_res.clock_tick != 0:
                        all_proposals.append(
                            {
                                "change_type": "mechanic",
                                "proposal_type": "update_agenda_clock",
                                "summary": f"{agenda_title}: {final_res.summary}",
                                "content": {
                                    "agenda_id": agenda_id,
                                    "agenda_title": agenda_title,
                                    "owner_name": owner_name,
                                    "tick": final_res.clock_tick,
                                    "move_details": final_res.final_decision,
                                    "move_summary": final_res.summary,
                                    "reasoning": f"Opp: {opp_res.reasoning} | Real: {real_res.reasoning}",
                                },
                                "magnitude": 5,
                                "scope": "regional",
                            }
                        )

                    # The decided move is what the world did: it is kept
                    # whatever kind the reconciler gave it. Only an explicit
                    # "none" (the faction waits) leaves no trace (P-1).
                    if str(final_res.change_type or "").strip().lower() not in {"", "none"}:
                        all_proposals.append(
                            {
                                "change_type": "create_fact",
                                "summary": final_res.summary,
                                "content": {
                                    "owner_name": owner_name,
                                    "move_details": final_res.final_decision,
                                    "move_summary": final_res.summary,
                                    "statement": f"{owner_name}: {final_res.final_decision}",
                                    "confidence": 0.8,
                                    "tags": ["simulacrum", "faction_move"],
                                },
                                "magnitude": 3,
                                "scope": "regional",
                            }
                        )

                except Exception as exc:  # noqa: BLE001  # reason: boundary logs and degrades gracefully (in _council_for)
                    logger.error(f"Simulacrum Council failed for agenda {agenda_title}: {exc}")

            return all_proposals

        # Agendas do not depend on each other: their councils run side by side,
        # a few at a time, and their moves keep the order of the agendas (M-36).
        limiter = anyio.CapacityLimiter(_COUNCILS_AT_ONCE)
        results: list[list[dict[str, Any]]] = [[] for _ in agendas]

        async def _run(index: int, agenda: dict[str, Any]) -> None:
            results[index] = await anyio.to_thread.run_sync(_council_for, agenda, limiter=limiter)

        async with anyio.create_task_group() as group:
            for index, agenda in enumerate(agendas):
                group.start_soon(_run, index, agenda)
        return [proposal for moves in results for proposal in moves]
