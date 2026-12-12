"""
Read a world's *setting* canon for marketplace publishing (MP-10).

LAYER: 1 (data-layer)
Authority: Any agent (read-only)

Unlike ``neo4j_get_universe_state`` (snapshots), this returns setting canon
only:

- facts attached directly to the universe (``HAS_FACT``) and **not** backed by
  a scene — facts recorded during play sessions stay private;
- no Events (they are play history);
- nothing retconned or player-meta (``player_knowledge``). Other levels stay:
  CanonKeeper commits many items (pack axioms, lore facts, relationships)
  with ``canon_level: proposed``, so a node's presence in Neo4j — not its
  level — is what makes it committed.

It also reports whether any exported node is backed by a ``Source`` (an
ingested document), which the marketplace uses to require an attestation.
The rows still carry internal ids; ``interop.marketplace_payloads`` turns them
into a payload without them.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from monitor_data.db.neo4j import get_neo4j_client

_EXCLUDED_LEVELS = ["retconned", "player_knowledge"]


def _native(record: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.to_native() if hasattr(v, "to_native") else v) for k, v in record.items()}


def neo4j_export_world_canon(universe_id: UUID | str) -> dict[str, Any]:
    """Return ``{universe, entities, facts, axioms, relationships, has_source_provenance}``.

    ``universe`` is None when the universe does not exist.
    """
    client = get_neo4j_client()
    uid = str(UUID(str(universe_id)))

    universe_rows = client.execute_read(
        """
        MATCH (u:Universe {id: $uid})
        RETURN u.name AS name, u.description AS description, u.genre AS genre,
               u.tone AS tone, u.tech_level AS tech_level
        """,
        {"uid": uid},
    )
    if not universe_rows:
        return {
            "universe": None,
            "entities": [],
            "facts": [],
            "axioms": [],
            "relationships": [],
            "has_source_provenance": False,
        }

    entity_rows = client.execute_read(
        """
        MATCH (u:Universe {id: $uid})-[:HAS_ENTITY]->(e:Entity)
        WHERE NOT coalesce(e.canon_level, 'canon') IN $excluded
        OPTIONAL MATCH (e)-[:DERIVES_FROM]->(a:Entity)
        RETURN e AS e, a.id AS archetype_id,
               EXISTS { MATCH (e)-[:SUPPORTED_BY]->(:Source) } AS sourced
        """,
        {"uid": uid, "excluded": _EXCLUDED_LEVELS},
    )
    entities = []
    sourced = False
    for row in entity_rows:
        data = _native(dict(row["e"]))
        data["archetype_id"] = row["archetype_id"]
        entities.append(data)
        sourced = sourced or bool(row["sourced"])

    fact_rows = client.execute_read(
        """
        MATCH (u:Universe {id: $uid})-[:HAS_FACT]->(f:Fact)
        WHERE NOT f:Event
          AND NOT coalesce(f.canon_level, 'canon') IN $excluded
          AND NOT EXISTS { MATCH (f)-[:SUPPORTED_BY]->(:Scene) }
        OPTIONAL MATCH (f)-[:INVOLVES]->(e:Entity)
        RETURN f AS f, collect(DISTINCT e.id) AS entity_ids,
               EXISTS { MATCH (f)-[:SUPPORTED_BY]->(:Source) } AS sourced
        """,
        {"uid": uid, "excluded": _EXCLUDED_LEVELS},
    )
    facts = []
    for row in fact_rows:
        data = _native(dict(row["f"]))
        data["entity_ids"] = [eid for eid in row["entity_ids"] if eid]
        facts.append(data)
        sourced = sourced or bool(row["sourced"])

    axiom_rows = client.execute_read(
        """
        MATCH (u:Universe {id: $uid})-[:HAS_AXIOM]->(a:Axiom)
        WHERE NOT coalesce(a.canon_level, 'canon') IN $excluded
        RETURN a AS a, EXISTS { MATCH (a)-[:SUPPORTED_BY]->(:Source) } AS sourced
        """,
        {"uid": uid, "excluded": _EXCLUDED_LEVELS},
    )
    axioms = []
    for row in axiom_rows:
        axioms.append(_native(dict(row["a"])))
        sourced = sourced or bool(row["sourced"])

    rel_rows = client.execute_read(
        """
        MATCH (u:Universe {id: $uid})-[:HAS_ENTITY]->(e1:Entity)-[r]->(e2:Entity)<-[:HAS_ENTITY]-(u)
        WHERE type(r) <> 'DERIVES_FROM'
        RETURN type(r) AS type, properties(r) AS props, e1.id AS from_id, e2.id AS to_id
        """,
        {"uid": uid},
    )
    relationships = [
        {
            "type": row["type"],
            "properties": _native(dict(row["props"] or {})),
            "from_id": row["from_id"],
            "to_id": row["to_id"],
        }
        for row in rel_rows
    ]

    return {
        "universe": _native(dict(universe_rows[0])),
        "entities": entities,
        "facts": facts,
        "axioms": axioms,
        "relationships": relationships,
        "has_source_provenance": sourced,
    }
