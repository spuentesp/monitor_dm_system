"""Game Systems routes – expose extracted game-system data (rules, attributes,
skills, resources, character creation) that lives in the ``game_systems``
MongoDB collection."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from monitor_data.tools.mongodb_tools import (
    mongodb_create_game_system,
    mongodb_delete_game_system,
    mongodb_get_game_system,
    mongodb_list_game_systems,
    mongodb_update_game_system,
)

from .entities import _build_game_system_create, _build_game_system_update, system_sharing
from .entities_schemas import RPGSystemCreateRequest, RPGSystemUpdateRequest
from monitor_ui.auth import Principal, get_current_user, require_admin
from monitor_ui.ownership import refuse_if_borrowed, require_game_system_editor, resource_route_guard

from .ingest_shared import db_op, validate_uuid

router = APIRouter(dependencies=[Depends(resource_route_guard)])


# reason: bare-typed helper that accepts a Pydantic GameSystemResponse | Any and returns dict; the helper is reused from create/update endpoints where mypy can't narrow the AsyncIOMotorClient cursor's yielded element type
def _system_to_dict(system) -> dict:  # type: ignore
    """Serialize a GameSystemResponse for the frontend."""
    return {
        "id": str(system.id),
        "name": system.name,
        "description": system.description,
        "version": system.version,
        "core_mechanic": system.core_mechanic.model_dump(mode="json"),
        "attributes": [a.model_dump(mode="json") for a in system.attributes],
        "skills": [s.model_dump(mode="json") for s in system.skills],
        "resources": [r.model_dump(mode="json") for r in system.resources],
        "custom_dice": system.custom_dice,
        "rules": [r.model_dump(mode="json") for r in system.rules],
        "character_creation": (
            system.character_creation.model_dump(mode="json") if system.character_creation else None
        ),
        "npc_stat_blocks": [b.model_dump(mode="json") for b in system.npc_stat_blocks],
        "npc_creation_rules": (
            system.npc_creation_rules.model_dump(mode="json") if system.npc_creation_rules else None
        ),
        "source_document_id": (str(system.source_document_id) if system.source_document_id else None),
        "is_builtin": system.is_builtin,
        **system_sharing(system),
        "created_at": system.created_at.isoformat(),
        "updated_at": system.updated_at.isoformat() if system.updated_at else None,
        "rule_count": len(system.rules),
        "attribute_count": len(system.attributes),
        "skill_count": len(system.skills),
        "resource_count": len(system.resources),
    }


# reason: same dynamic-dispatch typing gap as _system_to_dict — the list endpoint receives system items from a motor cursor yielding Any
def _system_summary(system) -> dict:  # type: ignore
    """Lightweight summary for list endpoints (omit large arrays)."""
    return {
        "id": str(system.id),
        "name": system.name,
        "description": system.description,
        "version": system.version,
        "is_builtin": system.is_builtin,
        **system_sharing(system),
        "source_document_id": (str(system.source_document_id) if system.source_document_id else None),
        "rule_count": len(system.rules),
        "attribute_count": len(system.attributes),
        "skill_count": len(system.skills),
        "resource_count": len(system.resources),
        "created_at": system.created_at.isoformat(),
        "updated_at": system.updated_at.isoformat() if system.updated_at else None,
    }


@router.get("/systems")
async def list_systems(
    include_builtin: bool = True,
    limit: int = 50,
    offset: int = 0,
    # reason: FastAPI/Pydantic v2 returns Any for the handler's returned dict-literal because response_model is absent; the inner payload (list of summaries) is uniform enough to declare an Annotated[] response_model in a follow-up
) -> dict:  # type: ignore
    """List game systems (summaries without full rule/attribute arrays)."""
    with db_op("Database unavailable"):
        result = mongodb_list_game_systems(include_builtin=include_builtin, limit=limit, offset=offset)
    return {
        "systems": [_system_summary(s) for s in result.systems],
        "total": result.total,
        "limit": result.limit,
        "offset": result.offset,
    }


@router.get("/systems/{system_id}")
# reason: FastAPI/Pydantic v2 returns Any for the handler's returned dict because response_model is absent; the helper _system_to_dict already returns dict so an explicit Annotated[] would close the gap
async def get_system(system_id: str) -> dict:  # type: ignore
    """Get a game system by ID, including all rules and character creation data."""
    uid = validate_uuid(system_id, "system_id")
    with db_op("Database unavailable"):
        system = mongodb_get_game_system(uid)
    if not system:
        raise HTTPException(404, "GameSystem not found")
    return _system_to_dict(system)


@router.get("/systems/{system_id}/rules")
async def get_system_rules(
    system_id: str,
    rule_type: str | None = None,
    # reason: FastAPI/Pydantic v2 returns Any for the handler's returned dict because response_model is absent; the payload is a uniform rules-by-type subset
) -> dict:  # type: ignore
    """Get just the rules for a game system, with optional type filter."""
    uid = validate_uuid(system_id, "system_id")
    with db_op("Database unavailable"):
        system = mongodb_get_game_system(uid)
    if not system:
        raise HTTPException(404, "GameSystem not found")

    rules = [r.model_dump(mode="json") for r in system.rules]
    if rule_type:
        rules = [r for r in rules if r.get("rule_type") == rule_type]

    return {
        "system_id": str(system.id),
        "system_name": system.name,
        "rule_count": len(rules),
        "rules": rules,
    }


# ---------------------------------------------------------------------------
# Authoring (F2-2 phase 7) — same builder pipeline as /api/entities/systems
# ---------------------------------------------------------------------------


@router.post("/systems", status_code=201)
async def create_system(body: RPGSystemCreateRequest, _admin: Principal = Depends(require_admin)) -> dict[str, Any]:
    """Hand-author a game system with no source PDF.

    Uses the exact same builder pipeline as ``POST /api/entities/systems``
    (``_build_game_system_create``), so both authoring surfaces produce
    structurally identical documents.
    """
    try:
        created = await asyncio.to_thread(mongodb_create_game_system, _build_game_system_create(body))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _system_to_dict(created)


@router.put("/systems/{system_id}")
async def update_system(
    system_id: str, body: RPGSystemUpdateRequest, principal: Principal = Depends(get_current_user)
) -> dict[str, Any]:
    """Targeted field patch on a game system (name, rules, attributes, …)."""
    uid = validate_uuid(system_id, "system_id")
    await require_game_system_editor(principal, system_id)
    try:
        updated = await asyncio.to_thread(mongodb_update_game_system, uid, _build_game_system_update(body))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _system_to_dict(updated)


@router.delete("/systems/{system_id}", status_code=204)
async def delete_system(system_id: str, force: bool = False, principal: Principal = Depends(get_current_user)) -> None:
    """Delete a game system. 409 while other users play with it, unless ``force``."""
    uid = validate_uuid(system_id, "system_id")
    await require_game_system_editor(principal, system_id)
    await refuse_if_borrowed(principal, system_id, force=force)
    try:
        await asyncio.to_thread(mongodb_delete_game_system, uid)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 422
        raise HTTPException(status_code=status, detail=msg) from exc
