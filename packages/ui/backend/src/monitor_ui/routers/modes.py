"""
Modes router — system operation mode management.

Exposes the three MONITOR modes (World Architect, Autonomous GM, GM Assistant)
plus their per-session context configuration.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from monitor_ui.auth import Principal, get_current_user
from monitor_ui.ownership import resource_route_guard

from .modes_schemas import ActiveMode, ModeConfig, SetActiveMode

router = APIRouter(dependencies=[Depends(resource_route_guard)])

# ---------------------------------------------------------------------------
# Static mode definitions
# ---------------------------------------------------------------------------

MODES = [
    {
        "id": "world_architect",
        "label": "World Architect",
        "tagline": "Build the Omniverse",
        "description": (
            "Define worlds, universes, and multiverses. Ingest lore books, "
            "session summaries, and player notes. Maintain facts, factions, "
            "geography, and the rules of reality. Fork timelines."
        ),
        "capabilities": [
            "Ingest and extract structured lore from documents",
            "Manage entities, factions, locations, and events",
            "Query and cross-reference canonical facts",
            "Fork alternate timelines and compare canons",
            "Define world axioms (magic, physics, tech level)",
        ],
        "color": "purple",
        "icon": "Globe",
    },
    {
        "id": "autonomous_gm",
        "label": "Autonomous GM",
        "tagline": "Solo Play — Full Narrative Control",
        "description": (
            "The system acts as your Game Master: narrating scenes, adjudicating "
            "rules, voicing NPCs with memory, and evolving the world based on "
            "your choices — all without a human GM at the table."
        ),
        "capabilities": [
            "Scene-by-scene GM narration with full context",
            "Rules adjudication for any RPG system",
            "Persistent NPC memory and personality",
            "Dynamic world-state evolution from player choices",
            "Canon commitment — decisions persist across sessions",
        ],
        "color": "cyan",
        "icon": "Bot",
    },
    {
        "id": "gm_assistant",
        "label": "GM Assistant",
        "tagline": "Co-Pilot for Human GMs",
        "description": (
            "Support human-led campaigns by recording what happens, tracking "
            "consequences, surfacing relevant lore, and suggesting what comes "
            "next — without replacing the GM's creative control."
        ),
        "capabilities": [
            "Live session recording and summarisation",
            "Automatic entity extraction from session notes",
            "Lore recall: 'What did we establish about X?'",
            "Consequence tracking and continuity alerts",
            "Plot thread and NPC relationship mapping",
        ],
        "color": "emerald",
        "icon": "Headphones",
    },
]

# Per-user active mode, in memory. One process-wide value let every user read
# the world, character and tone another user had set (SYS-6). It is a UI
# preference, so it is not persisted; a restart returns everyone to defaults.
_DEFAULT_ACTIVE: dict[str, Any] = {
    "mode_id": "autonomous_gm",
    "world_id": None,
    "character_id": None,
    "tone": "dramatic",
    "context_depth": "standard",
}
_ACTIVE_BY_USER: dict[str, dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("", response_model=list[ModeConfig])
async def list_modes() -> list[ModeConfig]:
    return [ModeConfig(**m) for m in MODES]


@router.get("/active", response_model=ActiveMode)
async def get_active_mode(principal: Principal = Depends(get_current_user)) -> ActiveMode:
    return ActiveMode(**_ACTIVE_BY_USER.get(str(principal.user_id), _DEFAULT_ACTIVE))


@router.post("/active", response_model=ActiveMode)
async def set_active_mode(
    body: SetActiveMode, principal: Principal = Depends(get_current_user)
) -> ActiveMode:
    current = {**_ACTIVE_BY_USER.get(str(principal.user_id), _DEFAULT_ACTIVE)}
    current.update(body.model_dump())
    _ACTIVE_BY_USER[str(principal.user_id)] = current
    return ActiveMode(**current)
