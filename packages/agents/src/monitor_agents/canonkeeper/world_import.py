"""
Materialize a marketplace world payload into a new universe (MP-11).

LAYER: 2 (agents)
Authority: CanonKeeper only — every Neo4j write goes through the keeper's MCP
tool calls (``neo4j_create_entity`` / ``_fact`` / ``_axiom`` /
``_relationship``).

The payload (``monitor_data.interop.marketplace_payloads``) uses payload-local
entity refs, so the import mints fresh ids in the importer's universe:
archetypes first, then instances (linked to their archetype), then facts,
axioms and relationships. Every created node records the listing it came from
as its provenance (``properties.imported_from_listing``).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog

from monitor_data.interop.marketplace_payloads import clean_world_payload

if TYPE_CHECKING:
    from monitor_agents.canonkeeper.agent import CanonKeeper

log = structlog.get_logger()


def _parse_id(raw: Any) -> str | None:
    """Pull the created node id out of a tool result (JSON string or dict)."""
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
    if isinstance(data, dict):
        value = data.get("id") or data.get("entity_id") or data.get("fact_id") or data.get("axiom_id")
        return str(value) if value else None
    return None


async def import_world_payload(
    keeper: CanonKeeper,
    payload: dict[str, Any],
    *,
    universe_id: UUID,
    listing_id: str,
) -> dict[str, Any]:
    """Create the payload's canon in ``universe_id``; return counts and skipped items.

    The payload is cleaned again first, so a stored listing that somehow
    carries extra fields cannot smuggle them into canon.
    """
    from monitor_agents.canonkeeper.agent import _axiom_authority_for_domain

    world = clean_world_payload(payload)
    uid = str(universe_id)
    provenance = {"imported_from_listing": listing_id}
    id_of: dict[str, str] = {}
    errors: list[str] = []
    counts = {"entities": 0, "facts": 0, "axioms": 0, "relationships": 0}

    # Archetypes before instances so DERIVES_FROM can point at them.
    ordered = sorted(world["entities"], key=lambda e: not e["is_archetype"])
    for entity in ordered:
        archetype_id = id_of.get(entity["archetype_ref"]) if entity["archetype_ref"] else None
        params = {
            "universe_id": uid,
            "name": entity["name"],
            "entity_type": entity["entity_type"],
            "sub_type": entity["sub_type"],
            "is_archetype": entity["is_archetype"],
            "description": entity["description"],
            "properties": {**entity["properties"], **provenance},
            "state_tags": entity["state_tags"],
            "archetype_id": archetype_id,
            "authority": "system",
            "canon_level": entity["canon_level"],
            "confidence": 1.0,
        }
        try:
            raw = await keeper.call_tool("neo4j_create_entity", {"params": params})
            keeper._check_tool_error(raw, "neo4j_create_entity")
        except Exception as exc:  # noqa: BLE001  # reason: one bad item must not abort the whole world; reported in errors
            errors.append(f"entity {entity['name']}: {exc}")
            continue
        new_id = _parse_id(raw)
        if new_id is None:
            errors.append(f"entity {entity['name']}: no id returned")
            continue
        id_of[entity["ref"]] = new_id
        counts["entities"] += 1

    for fact in world["facts"]:
        fact_params: dict[str, Any] = {
            "universe_id": uid,
            "statement": fact["statement"],
            "fact_type": fact["fact_type"],
            "magnitude": fact["magnitude"],
            "scope": fact["scope"],
            "canon_level": fact["canon_level"],
            "entity_ids": [id_of[r] for r in fact["entity_refs"] if r in id_of] or None,
            "properties": dict(provenance),
        }
        if fact["knowledge_scope"]:
            fact_params["knowledge_scope"] = fact["knowledge_scope"]
        try:
            raw = await keeper.call_tool("neo4j_create_fact", {"params": fact_params})
            keeper._check_tool_error(raw, "neo4j_create_fact")
            counts["facts"] += 1
        except Exception as exc:  # noqa: BLE001  # reason: one bad item must not abort the whole world; reported in errors
            errors.append(f"fact {fact['statement'][:60]}: {exc}")

    for axiom in world["axioms"]:
        axiom_params = {
            "universe_id": uid,
            "statement": axiom["statement"],
            "domain": axiom["domain"],
            "confidence": axiom["confidence"],
            "canon_level": "canon",
            "authority": _axiom_authority_for_domain(axiom["domain"]),
            "properties": dict(provenance),
        }
        try:
            raw = await keeper.call_tool("neo4j_create_axiom", {"params": axiom_params})
            keeper._check_tool_error(raw, "neo4j_create_axiom")
            counts["axioms"] += 1
        except Exception as exc:  # noqa: BLE001  # reason: one bad item must not abort the whole world; reported in errors
            errors.append(f"axiom {axiom['statement'][:60]}: {exc}")

    for rel in world["relationships"]:
        from_id, to_id = id_of.get(rel["from_ref"]), id_of.get(rel["to_ref"])
        if from_id is None or to_id is None:
            errors.append(f"relationship {rel['type']}: an endpoint was not created")
            continue
        rel_params = {
            "from_entity_id": from_id,
            "to_entity_id": to_id,
            "rel_type": rel["type"],
            "category": rel["category"] or keeper._REL_CATEGORY_MAP.get(rel["type"], "generic"),
            "properties": {**rel["properties"], **provenance},
        }
        try:
            raw = await keeper.call_tool("neo4j_create_relationship", {"params": rel_params})
            keeper._check_tool_error(raw, "neo4j_create_relationship")
            counts["relationships"] += 1
        except Exception as exc:  # noqa: BLE001  # reason: one bad item must not abort the whole world; reported in errors
            errors.append(f"relationship {rel['type']}: {exc}")

    log.info("world_payload_imported", universe_id=uid, listing_id=listing_id, errors=len(errors), **counts)
    return {"counts": counts, "errors": errors[:50], "error_count": len(errors)}
