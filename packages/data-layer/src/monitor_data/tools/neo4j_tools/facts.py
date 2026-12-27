"""
Auto-extracted module.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from monitor_data.db.neo4j import get_neo4j_client
from monitor_data.schemas.base import AxiomAuthority, CanonLevel, KnowledgeScope
from monitor_data.schemas.facts import (
    AxiomCreate,
    AxiomFilter,
    AxiomResponse,
    AxiomUpdate,
    EventCreate,
    EventFilter,
    EventResponse,
    EventUpdate,
    FactCreate,
    FactFilter,
    FactResponse,
    FactStatus,
    FactUpdate,
)
from monitor_data.tools._shared import to_native_datetime as _to_native_datetime
from monitor_data.tools.neo4j_tools._helpers import verify_node_exists

# FACT OPERATIONS
# =============================================================================


def _flatten_for_neo4j(value: Any) -> Any:
    """Recursively coerce ``value`` so every leaf is a primitive Neo4j accepts.

    Neo4j property values can only be primitives or arrays of primitives.
    When CanonKeeper hands us a ``properties`` dict that contains nested
    Maps (the scene_end checkpoint emits ``{scene_id, story_id, kind}``)
    the underlying Cypher ``CREATE`` raises
    ``Property values can only be of primitive types or arrays thereof``.
    Serialize any nested structure to a JSON string so the round-trip
    preserves the original shape without the Cypher type constraint.
    """
    import json

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return json.dumps(value, default=str, sort_keys=True)
    if isinstance(value, (list, tuple, set)):
        out = []
        for v in value:
            if isinstance(v, (dict, list)):
                out.append(json.dumps(v, default=str, sort_keys=True))
            else:
                out.append(v)
        return out
    return str(value)


def _flatten_properties(props: dict[str, Any] | None) -> dict[str, Any] | None:
    """Apply ``_flatten_for_neo4j`` to every value in a properties dict."""
    if props is None:
        return None
    return {k: _flatten_for_neo4j(v) for k, v in props.items()}


def _serialize_properties(props: dict[str, Any] | None) -> str | None:
    """Serialize a properties dict to a single JSON string property value.

    Neo4j property values must be primitives or arrays of primitives --
    a dict can NEVER be assigned to a single property (``f.properties =
    $properties``), even after ``_flatten_properties`` has flattened its
    OWN nested values, because the outer dict itself is still a Map.
    Storing the whole (flattened) dict as one JSON string is the only way
    to keep a single ``properties`` property while round-tripping an
    arbitrary dict shape.
    """
    import json

    flat = _flatten_properties(props)
    if flat is None:
        return None
    return json.dumps(flat, sort_keys=True)


def _deserialize_properties(value: Any) -> dict[str, Any] | None:
    """Inverse of ``_serialize_properties``. Tolerates None/non-string."""
    import json

    if not value:
        return None
    if isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def neo4j_create_fact(params: FactCreate) -> FactResponse:
    """
    Create a new Fact node with provenance and entity relationships.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        params: Fact creation parameters

    Returns:
        FactResponse with created fact data

    Raises:
        ValueError: If universe_id doesn't exist or entity references are invalid
    """
    client = get_neo4j_client()

    # Verify universe exists
    verify_node_exists(client, "Universe", params.universe_id)

    # Verify entity references if provided
    if params.entity_ids:
        requested_ids = [str(entity_id) for entity_id in params.entity_ids]
        entity_check_query = """
        MATCH (e)
        WHERE (e:Entity OR e:EntityArchetype OR e:EntityInstance)
          AND e.id IN $entity_ids
        RETURN collect(DISTINCT e.id) as ids
        """
        result = client.execute_read(entity_check_query, {"entity_ids": requested_ids})
        if not result:
            raise ValueError(f"Entity {requested_ids[0]} not found")
        if "ids" in result[0]:
            found_ids = set(result[0].get("ids", []) or [])
            missing_ids = [entity_id for entity_id in requested_ids if entity_id not in found_ids]
            if missing_ids:
                raise ValueError(f"Entity {missing_ids[0]} not found")

    # Verify source references if provided
    if params.source_ids:
        requested_ids = [str(source_id) for source_id in params.source_ids]
        source_check_query = """
        MATCH (s:Source)
        WHERE s.id IN $source_ids
        RETURN collect(DISTINCT s.id) as ids
        """
        result = client.execute_read(source_check_query, {"source_ids": requested_ids})
        if not result:
            raise ValueError(f"Source {requested_ids[0]} not found")
        if "ids" in result[0]:
            found_ids = set(result[0].get("ids", []) or [])
            missing_ids = [source_id for source_id in requested_ids if source_id not in found_ids]
            if missing_ids:
                raise ValueError(f"Source {missing_ids[0]} not found")

    # Verify scene references if provided
    if params.scene_ids:
        requested_ids = [str(scene_id) for scene_id in params.scene_ids]
        scene_check_query = """
        MATCH (sc:Scene)
        WHERE sc.id IN $scene_ids
        RETURN collect(DISTINCT sc.id) as ids
        """
        result = client.execute_read(scene_check_query, {"scene_ids": requested_ids})
        if not result:
            raise ValueError(f"Scene {requested_ids[0]} not found")
        if "ids" in result[0]:
            found_ids = set(result[0].get("ids", []) or [])
            missing_ids = [scene_id for scene_id in requested_ids if scene_id not in found_ids]
            if missing_ids:
                raise ValueError(f"Scene {missing_ids[0]} not found")

    # Verify replaces reference if provided
    if params.replaces:
        replaces_check_query = """
        MATCH (old:Fact {id: $replaces_id})
        RETURN old.id as id
        """
        result = client.execute_read(replaces_check_query, {"replaces_id": str(params.replaces)})
        if not result:
            raise ValueError(f"Fact to replace {params.replaces} not found")

    # Create fact
    fact_id = params.id or uuid4()
    created_at = datetime.now(UTC)

    create_query = """
    MATCH (u:Universe {id: $universe_id})
    CREATE (f:Fact {
        id: $id,
        universe_id: $universe_id,
        statement: $statement,
        fact_type: $fact_type,
        magnitude: $magnitude,
        scope: $scope,
        time_ref: CASE WHEN $time_ref IS NOT NULL THEN datetime($time_ref) ELSE null END,
        duration: $duration,
        canon_level: $canon_level,
        knowledge_scope: $knowledge_scope,
        confidence: $confidence,
        authority: $authority,
        status: $status,
        created_at: datetime($created_at),
        replaces: $replaces,
        witnesses: $witnesses,
        properties: $properties
    })
    CREATE (u)-[:HAS_FACT]->(f)
    RETURN f
    """

    client.execute_write(
        create_query,
        {
            "id": str(fact_id),
            "universe_id": str(params.universe_id),
            "statement": params.statement,
            "fact_type": params.fact_type.value,
            "magnitude": params.magnitude,
            "scope": params.scope.value,
            "time_ref": params.time_ref.isoformat() if params.time_ref else None,
            "duration": params.duration,
            "canon_level": params.canon_level.value,
            "knowledge_scope": params.knowledge_scope.value,
            "confidence": params.confidence,
            "authority": params.authority.value,
            "status": params.status.value,
            "created_at": created_at.isoformat(),
            "replaces": str(params.replaces) if params.replaces else None,
            # Who was present when this fact formed (Task 8) — an array
            # property so the who-knows-what filter can read it back.
            "witnesses": [str(w) for w in (params.witnesses or [])],
            "properties": _serialize_properties(params.properties),
        },
    )

    # Create INVOLVES edges to entities
    if params.entity_ids:
        entity_edge_query = """
        MATCH (f:Fact {id: $fact_id})
        UNWIND $entity_ids AS entity_id
        MATCH (e {id: entity_id})
        WHERE e:Entity OR e:EntityArchetype OR e:EntityInstance
        MERGE (f)-[:INVOLVES]->(e)
        """
        client.execute_write(
            entity_edge_query,
            {
                "fact_id": str(fact_id),
                "entity_ids": [str(entity_id) for entity_id in params.entity_ids],
            },
        )

    # Create SUPPORTED_BY edges to sources
    if params.source_ids:
        source_edge_query = """
        MATCH (f:Fact {id: $fact_id})
        UNWIND $source_ids AS source_id
        MATCH (s:Source {id: source_id})
        MERGE (f)-[:SUPPORTED_BY]->(s)
        """
        client.execute_write(
            source_edge_query,
            {
                "fact_id": str(fact_id),
                "source_ids": [str(source_id) for source_id in params.source_ids],
            },
        )

    # Create SUPPORTED_BY edges to scenes
    if params.scene_ids:
        scene_edge_query = """
        MATCH (f:Fact {id: $fact_id})
        UNWIND $scene_ids AS scene_id
        MATCH (sc:Scene {id: scene_id})
        MERGE (f)-[:SUPPORTED_BY]->(sc)
        """
        client.execute_write(
            scene_edge_query,
            {
                "fact_id": str(fact_id),
                "scene_ids": [str(scene_id) for scene_id in params.scene_ids],
            },
        )

    # Create REPLACES edge if this retcons another fact
    if params.replaces:
        replaces_edge_query = """
        MATCH (f:Fact {id: $fact_id})
        MATCH (old:Fact {id: $replaces_id})
        CREATE (f)-[:REPLACES]->(old)
        SET old.canon_level = $retconned_level
        SET old.status = $superseded_status
        """
        client.execute_write(
            replaces_edge_query,
            {
                "fact_id": str(fact_id),
                "replaces_id": str(params.replaces),
                "retconned_level": CanonLevel.RETCONNED.value,
                "superseded_status": FactStatus.SUPERSEDED.value,
            },
        )

    # Retrieve with relationships
    fact = neo4j_get_fact(fact_id)
    if fact is None:
        raise ValueError(f"Failed to retrieve created fact {fact_id}")
    return fact


def neo4j_get_fact(fact_id: UUID) -> FactResponse | None:
    """
    Get a Fact by ID with all relationships and provenance chain.

    Authority: Any agent (read-only)
    Use Case: DL-3

    Args:
        fact_id: UUID of the fact

    Returns:
        FactResponse if found, None otherwise
    """
    client = get_neo4j_client()

    query = """
    MATCH (f:Fact {id: $id})
    OPTIONAL MATCH (f)-[:INVOLVES]->(e)
    WHERE e:EntityArchetype OR e:EntityInstance
    OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(s:Source)
    OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(sc:Scene)
    RETURN f,
           collect(DISTINCT e.id) as entity_ids,
           collect(DISTINCT s.id) as source_ids,
           collect(DISTINCT sc.id) as scene_ids
    """
    result = client.execute_read(query, {"id": str(fact_id)})

    if not result:
        return None

    record = result[0]
    f = record["f"]

    return FactResponse(
        id=UUID(f["id"]),
        universe_id=UUID(f["universe_id"]),
        statement=f["statement"],
        fact_type=f["fact_type"],
        magnitude=f.get("magnitude", 1),
        scope=f.get("scope", "local"),
        time_ref=_to_native_datetime(f.get("time_ref")),
        duration=f.get("duration"),
        canon_level=f["canon_level"],
        knowledge_scope=f.get("knowledge_scope", KnowledgeScope.WORLD.value),
        confidence=f["confidence"],
        authority=f["authority"],
        status=f.get("status", FactStatus.ACTIVE.value),
        created_at=_to_native_datetime(f["created_at"]),
        replaces=UUID(f["replaces"]) if f.get("replaces") else None,
        properties=_deserialize_properties(f.get("properties")),
        witnesses=[UUID(str(w)) for w in (f.get("witnesses") or [])],
        entity_ids=[UUID(eid) for eid in record["entity_ids"] if eid],
        source_ids=[UUID(sid) for sid in record["source_ids"] if sid],
        snippet_ids=[],  # Snippets not stored in Neo4j
        scene_ids=[UUID(scid) for scid in record["scene_ids"] if scid],
    )


def neo4j_list_facts(filters: FactFilter | None = None) -> list[FactResponse]:
    """
    List facts with optional filtering and pagination.

    Authority: Any agent (read-only)
    Use Case: DL-3

    Args:
        filters: Optional filter parameters

    Returns:
        List of FactResponse objects
    """
    client = get_neo4j_client()

    if filters is None:
        filters = FactFilter()

    # Build WHERE clause
    where_clauses = []
    params: dict[str, Any] = {
        "limit": filters.limit,
        "offset": filters.offset,
    }

    if filters.universe_id:
        where_clauses.append("f.universe_id = $universe_id")
        params["universe_id"] = str(filters.universe_id)

    if filters.fact_type:
        where_clauses.append("f.fact_type = $fact_type")
        params["fact_type"] = filters.fact_type.value

    if filters.canon_level:
        where_clauses.append("f.canon_level = $canon_level")
        params["canon_level"] = filters.canon_level.value

    if filters.status:
        where_clauses.append("f.status = $status")
        params["status"] = filters.status.value

    if filters.min_magnitude > 1:
        where_clauses.append("f.magnitude >= $min_magnitude")
        params["min_magnitude"] = filters.min_magnitude

    if filters.scope:
        where_clauses.append("f.scope = $scope")
        params["scope"] = filters.scope.value

    if filters.authority:
        where_clauses.append("f.authority = $authority")
        params["authority"] = filters.authority.value

    # Handle entity filter separately
    if filters.entity_id:
        # When filtering by entity, we need to match the INVOLVES relationship
        # and combine it with other filters using AND
        where_clauses.insert(0, "e.id = $entity_id")
        where_clause = "WHERE " + " AND ".join(where_clauses)

        query = f"""
        MATCH (f:Fact)-[:INVOLVES]->(e)
        {where_clause}
        OPTIONAL MATCH (f)-[:INVOLVES]->(e2)
        WHERE e2:EntityArchetype OR e2:EntityInstance
        OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(s:Source)
        OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(sc:Scene)
        RETURN f,
               collect(DISTINCT e2.id) as entity_ids,
               collect(DISTINCT s.id) as source_ids,
               collect(DISTINCT sc.id) as scene_ids
        ORDER BY f.created_at DESC, f.id ASC
        SKIP $offset
        LIMIT $limit
        """
        params["entity_id"] = str(filters.entity_id)
    else:
        where_clause = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        query = f"""
        MATCH (f:Fact)
        {where_clause}
        OPTIONAL MATCH (f)-[:INVOLVES]->(e)
        WHERE e:EntityArchetype OR e:EntityInstance
        OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(s:Source)
        OPTIONAL MATCH (f)-[:SUPPORTED_BY]->(sc:Scene)
        RETURN f,
               collect(DISTINCT e.id) as entity_ids,
               collect(DISTINCT s.id) as source_ids,
               collect(DISTINCT sc.id) as scene_ids
        ORDER BY f.created_at DESC, f.id ASC
        SKIP $offset
        LIMIT $limit
        """

    results = client.execute_read(query, params)

    facts = []
    for record in results:
        f = record["f"]
        facts.append(
            FactResponse(
                id=UUID(f["id"]),
                universe_id=UUID(f["universe_id"]),
                statement=f["statement"],
                fact_type=f["fact_type"],
                magnitude=f.get("magnitude", 1),
                scope=f.get("scope", "local"),
                time_ref=_to_native_datetime(f.get("time_ref")),
                duration=f.get("duration"),
                canon_level=f["canon_level"],
                knowledge_scope=f.get("knowledge_scope", KnowledgeScope.WORLD.value),
                confidence=f["confidence"],
                authority=f["authority"],
                status=f.get("status", FactStatus.ACTIVE.value),
                created_at=_to_native_datetime(f["created_at"]),
                replaces=UUID(f["replaces"]) if f.get("replaces") else None,
                properties=_deserialize_properties(f.get("properties")),
                witnesses=[UUID(str(w)) for w in (f.get("witnesses") or [])],
                entity_ids=[UUID(eid) for eid in record["entity_ids"] if eid],
                source_ids=[UUID(sid) for sid in record["source_ids"] if sid],
                snippet_ids=[],
                scene_ids=[UUID(scid) for scid in record["scene_ids"] if scid],
            )
        )

    return facts


def neo4j_update_fact(fact_id: UUID, params: FactUpdate) -> FactResponse:
    """
    Update a Fact's mutable fields.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        fact_id: UUID of the fact to update
        params: Update parameters

    Returns:
        FactResponse with updated fact data

    Raises:
        ValueError: If fact doesn't exist
    """
    client = get_neo4j_client()

    # Verify fact exists
    verify_node_exists(client, "Fact", fact_id)

    # Build SET clause for only provided fields
    set_clauses = []
    update_params: dict[str, Any] = {"id": str(fact_id)}

    if params.statement is not None:
        set_clauses.append("f.statement = $statement")
        update_params["statement"] = params.statement

    if params.canon_level is not None:
        set_clauses.append("f.canon_level = $canon_level")
        update_params["canon_level"] = params.canon_level.value

    if params.knowledge_scope is not None:
        set_clauses.append("f.knowledge_scope = $knowledge_scope")
        update_params["knowledge_scope"] = params.knowledge_scope.value

    if params.status is not None:
        set_clauses.append("f.status = $status")
        update_params["status"] = params.status.value

    if params.confidence is not None:
        set_clauses.append("f.confidence = $confidence")
        update_params["confidence"] = params.confidence

    if params.properties is not None:
        set_clauses.append("f.properties = $properties")
        update_params["properties"] = _serialize_properties(params.properties)

    if not set_clauses:
        # No updates, just return current state
        existing_fact = neo4j_get_fact(fact_id)
        if existing_fact is None:
            raise ValueError(f"Fact {fact_id} not found after verification")
        return existing_fact

    set_clause = ", ".join(set_clauses)
    update_query = f"""
    MATCH (f:Fact {{id: $id}})
    SET {set_clause}
    RETURN f
    """

    client.execute_write(update_query, update_params)

    # Retrieve updated fact with relationships
    updated_fact = neo4j_get_fact(fact_id)
    if updated_fact is None:
        raise ValueError(f"Fact {fact_id} not found after update")
    return updated_fact


def neo4j_delete_fact(fact_id: UUID, force: bool = False) -> dict[str, Any]:
    """
    Delete a Fact node.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        fact_id: UUID of the fact to delete
        force: If True, allow deletion of canon facts. If False, prevent deletion of canon facts.

    Returns:
        Dict with deletion status

    Raises:
        ValueError: If fact doesn't exist or is canon (when force=False)
    """
    client = get_neo4j_client()

    # Verify fact exists
    verify_query = """
    MATCH (f:Fact {id: $id})
    RETURN f.canon_level as canon_level
    """
    result = client.execute_read(verify_query, {"id": str(fact_id)})
    if not result:
        raise ValueError(f"Fact {fact_id} not found")

    canon_level = result[0]["canon_level"]

    # Prevent deletion of canon facts unless force=True
    if canon_level == CanonLevel.CANON.value and not force:
        raise ValueError(
            f"Cannot delete canon fact {fact_id} without force=True. "
            "Canon facts must be explicitly retconned before deletion."
        )

    # Delete fact and all relationships
    delete_query = """
    MATCH (f:Fact {id: $id})
    DETACH DELETE f
    """
    client.execute_write(delete_query, {"id": str(fact_id)})

    return {
        "fact_id": str(fact_id),
        "deleted": True,
        "canon_level": canon_level,
        "forced": force,
    }


# =============================================================================
# EVENT OPERATIONS
# =============================================================================


def neo4j_create_event(params: EventCreate) -> EventResponse:
    """
    Create a new Event node with temporal properties and timeline edges.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        params: Event creation parameters

    Returns:
        EventResponse with created event data

    Raises:
        ValueError: If universe_id doesn't exist or entity/scene references are invalid
    """
    client = get_neo4j_client()

    # Verify universe exists
    verify_node_exists(client, "Universe", params.universe_id)

    # Verify scene if provided
    if params.scene_id:
        scene_check_query = """
        MATCH (sc:Scene {id: $scene_id})
        RETURN sc.id as id
        """
        result = client.execute_read(scene_check_query, {"scene_id": str(params.scene_id)})
        if not result:
            raise ValueError(f"Scene {params.scene_id} not found")

    # Verify entity references if provided
    if params.entity_ids:
        entity_check_query = """
        MATCH (e {id: $entity_id})
        WHERE e:EntityArchetype OR e:EntityInstance
        RETURN e.id as id
        """
        for entity_id in params.entity_ids:
            result = client.execute_read(entity_check_query, {"entity_id": str(entity_id)})
            if not result:
                raise ValueError(f"Entity {entity_id} not found")

    # Verify source references if provided
    if params.source_ids:
        source_check_query = """
        MATCH (s:Source {id: $source_id})
        RETURN s.id as id
        """
        for source_id in params.source_ids:
            result = client.execute_read(source_check_query, {"source_id": str(source_id)})
            if not result:
                raise ValueError(f"Source {source_id} not found")

    # Verify timeline_after event references if provided
    if params.timeline_after:
        event_check_query = """
        MATCH (ev:Event {id: $event_id})
        RETURN ev.id as id
        """
        for after_id in params.timeline_after:
            result = client.execute_read(event_check_query, {"event_id": str(after_id)})
            if not result:
                raise ValueError(f"Timeline after event {after_id} not found")

    # Verify timeline_before event references if provided
    if params.timeline_before:
        event_check_query = """
        MATCH (ev:Event {id: $event_id})
        RETURN ev.id as id
        """
        for before_id in params.timeline_before:
            result = client.execute_read(event_check_query, {"event_id": str(before_id)})
            if not result:
                raise ValueError(f"Timeline before event {before_id} not found")

    # Verify causes event references if provided
    if params.causes:
        event_check_query = """
        MATCH (ev:Event {id: $event_id})
        RETURN ev.id as id
        """
        for caused_id in params.causes:
            result = client.execute_read(event_check_query, {"event_id": str(caused_id)})
            if not result:
                raise ValueError(f"Caused event {caused_id} not found")

    # Create event
    event_id = params.id or uuid4()
    created_at = datetime.now(UTC)

    create_query = """
    MATCH (u:Universe {id: $universe_id})
    CREATE (ev:Event {
        id: $id,
        universe_id: $universe_id,
        scene_id: $scene_id,
        title: $title,
        description: $description,
        start_time: datetime($start_time),
        end_time: CASE WHEN $end_time IS NOT NULL THEN datetime($end_time) ELSE null END,
        magnitude: $magnitude,
        scope: $scope,
        canon_level: $canon_level,
        knowledge_scope: $knowledge_scope,
        confidence: $confidence,
        authority: $authority,
        created_at: datetime($created_at),
        properties: $properties
    })
    CREATE (u)-[:HAS_EVENT]->(ev)
    RETURN ev
    """

    client.execute_write(
        create_query,
        {
            "id": str(event_id),
            "universe_id": str(params.universe_id),
            "scene_id": str(params.scene_id) if params.scene_id else None,
            "title": params.title,
            "description": params.description,
            "start_time": params.start_time.isoformat(),
            "end_time": params.end_time.isoformat() if params.end_time else None,
            "magnitude": params.magnitude,
            "scope": params.scope.value,
            "canon_level": params.canon_level.value,
            "knowledge_scope": params.knowledge_scope.value,
            "confidence": params.confidence,
            "authority": params.authority.value,
            "created_at": created_at.isoformat(),
            "properties": _serialize_properties(params.properties),
        },
    )

    # Create INVOLVES edges to entities
    if params.entity_ids:
        entity_edge_query = """
        MATCH (ev:Event {id: $event_id})
        MATCH (e {id: $entity_id})
        WHERE e:EntityArchetype OR e:EntityInstance
        CREATE (ev)-[:INVOLVES]->(e)
        """
        for entity_id in params.entity_ids:
            client.execute_write(
                entity_edge_query,
                {"event_id": str(event_id), "entity_id": str(entity_id)},
            )

    # Create SUPPORTED_BY edges to sources
    if params.source_ids:
        source_edge_query = """
        MATCH (ev:Event {id: $event_id})
        MATCH (s:Source {id: $source_id})
        CREATE (ev)-[:SUPPORTED_BY]->(s)
        """
        for source_id in params.source_ids:
            client.execute_write(
                source_edge_query,
                {"event_id": str(event_id), "source_id": str(source_id)},
            )

    # Create timeline edges (AFTER)
    if params.timeline_after:
        for after_id in params.timeline_after:
            after_edge_query = """
            MATCH (ev1:Event {id: $event_id})
            MATCH (ev2:Event {id: $after_id})
            CREATE (ev1)-[:AFTER]->(ev2)
            """
            client.execute_write(
                after_edge_query,
                {"event_id": str(event_id), "after_id": str(after_id)},
            )

    # Create timeline edges (BEFORE)
    if params.timeline_before:
        for before_id in params.timeline_before:
            before_edge_query = """
            MATCH (ev1:Event {id: $event_id})
            MATCH (ev2:Event {id: $before_id})
            CREATE (ev1)-[:BEFORE]->(ev2)
            """
            client.execute_write(
                before_edge_query,
                {"event_id": str(event_id), "before_id": str(before_id)},
            )

    # Create CAUSES edges
    if params.causes:
        for caused_id in params.causes:
            causes_edge_query = """
            MATCH (ev1:Event {id: $event_id})
            MATCH (ev2:Event {id: $caused_id})
            CREATE (ev1)-[:CAUSES]->(ev2)
            """
            client.execute_write(
                causes_edge_query,
                {"event_id": str(event_id), "caused_id": str(caused_id)},
            )

    # Retrieve with relationships
    event = neo4j_get_event(event_id)
    if event is None:
        raise ValueError(f"Failed to retrieve created event {event_id}")
    return event


def neo4j_get_event(event_id: UUID) -> EventResponse | None:
    """
    Get an Event by ID with all relationships.

    Authority: Any agent (read-only)
    Use Case: DL-3

    Args:
        event_id: UUID of the event

    Returns:
        EventResponse if found, None otherwise
    """
    client = get_neo4j_client()

    query = """
    MATCH (ev:Event {id: $id})
    OPTIONAL MATCH (ev)-[:INVOLVES]->(e)
    WHERE e:EntityArchetype OR e:EntityInstance
    OPTIONAL MATCH (ev)-[:SUPPORTED_BY]->(s:Source)
    OPTIONAL MATCH (ev)-[:AFTER]->(after:Event)
    OPTIONAL MATCH (ev)-[:BEFORE]->(before:Event)
    OPTIONAL MATCH (ev)-[:CAUSES]->(caused:Event)
    RETURN ev,
           collect(DISTINCT e.id) as entity_ids,
           collect(DISTINCT s.id) as source_ids,
           collect(DISTINCT after.id) as timeline_after,
           collect(DISTINCT before.id) as timeline_before,
           collect(DISTINCT caused.id) as causes
    """
    result = client.execute_read(query, {"id": str(event_id)})

    if not result:
        return None

    record = result[0]
    ev = record["ev"]

    return EventResponse(
        id=UUID(ev["id"]),
        universe_id=UUID(ev["universe_id"]),
        scene_id=UUID(ev["scene_id"]) if ev.get("scene_id") else None,
        title=ev["title"],
        description=ev.get("description"),
        start_time=_to_native_datetime(ev["start_time"]),
        end_time=_to_native_datetime(ev.get("end_time")),
        magnitude=ev.get("magnitude", 5),
        scope=ev.get("scope", "local"),
        canon_level=ev["canon_level"],
        knowledge_scope=ev.get("knowledge_scope", KnowledgeScope.WORLD.value),
        confidence=ev["confidence"],
        authority=ev["authority"],
        created_at=_to_native_datetime(ev["created_at"]),
        properties=_deserialize_properties(ev.get("properties")),
        entity_ids=[UUID(eid) for eid in record["entity_ids"] if eid],
        source_ids=[UUID(sid) for sid in record["source_ids"] if sid],
        timeline_after=[UUID(aid) for aid in record["timeline_after"] if aid],
        timeline_before=[UUID(bid) for bid in record["timeline_before"] if bid],
        causes=[UUID(cid) for cid in record["causes"] if cid],
    )


def neo4j_list_events(filters: EventFilter | None = None) -> list[EventResponse]:
    """
    List events with optional filtering and pagination.

    Authority: Any agent (read-only)
    Use Case: DL-3

    Args:
        filters: Optional filter parameters

    Returns:
        List of EventResponse objects
    """
    client = get_neo4j_client()

    if filters is None:
        filters = EventFilter()

    # Build WHERE clause
    where_clauses = []
    params: dict[str, Any] = {
        "limit": filters.limit,
        "offset": filters.offset,
    }

    if filters.universe_id:
        where_clauses.append("ev.universe_id = $universe_id")
        params["universe_id"] = str(filters.universe_id)

    if filters.scene_id:
        where_clauses.append("ev.scene_id = $scene_id")
        params["scene_id"] = str(filters.scene_id)

    if filters.canon_level:
        where_clauses.append("ev.canon_level = $canon_level")
        params["canon_level"] = filters.canon_level.value

    if filters.min_magnitude > 1:
        where_clauses.append("ev.magnitude >= $min_magnitude")
        params["min_magnitude"] = filters.min_magnitude

    if filters.scope:
        where_clauses.append("ev.scope = $scope")
        params["scope"] = filters.scope.value

    if filters.start_after:
        where_clauses.append("ev.start_time >= datetime($start_after)")
        params["start_after"] = filters.start_after.isoformat()

    if filters.start_before:
        where_clauses.append("ev.start_time <= datetime($start_before)")
        params["start_before"] = filters.start_before.isoformat()

    # Handle entity filter separately
    if filters.entity_id:
        # When filtering by entity, we need to match the INVOLVES relationship
        # and combine it with other filters using AND
        where_clauses.insert(0, "e.id = $entity_id")
        where_clause = "WHERE " + " AND ".join(where_clauses)

        query = f"""
        MATCH (ev:Event)-[:INVOLVES]->(e)
        {where_clause}
        OPTIONAL MATCH (ev)-[:INVOLVES]->(e2)
        WHERE e2:EntityArchetype OR e2:EntityInstance
        OPTIONAL MATCH (ev)-[:SUPPORTED_BY]->(s:Source)
        OPTIONAL MATCH (ev)-[:AFTER]->(after:Event)
        OPTIONAL MATCH (ev)-[:BEFORE]->(before:Event)
        OPTIONAL MATCH (ev)-[:CAUSES]->(caused:Event)
        RETURN ev,
               collect(DISTINCT e2.id) as entity_ids,
               collect(DISTINCT s.id) as source_ids,
               collect(DISTINCT after.id) as timeline_after,
               collect(DISTINCT before.id) as timeline_before,
               collect(DISTINCT caused.id) as causes
        ORDER BY ev.start_time DESC
        SKIP $offset
        LIMIT $limit
        """
        params["entity_id"] = str(filters.entity_id)
    else:
        where_clause = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        query = f"""
        MATCH (ev:Event)
        {where_clause}
        OPTIONAL MATCH (ev)-[:INVOLVES]->(e)
        WHERE e:EntityArchetype OR e:EntityInstance
        OPTIONAL MATCH (ev)-[:SUPPORTED_BY]->(s:Source)
        OPTIONAL MATCH (ev)-[:AFTER]->(after:Event)
        OPTIONAL MATCH (ev)-[:BEFORE]->(before:Event)
        OPTIONAL MATCH (ev)-[:CAUSES]->(caused:Event)
        RETURN ev,
               collect(DISTINCT e.id) as entity_ids,
               collect(DISTINCT s.id) as source_ids,
               collect(DISTINCT after.id) as timeline_after,
               collect(DISTINCT before.id) as timeline_before,
               collect(DISTINCT caused.id) as causes
        ORDER BY ev.start_time DESC
        SKIP $offset
        LIMIT $limit
        """

    results = client.execute_read(query, params)

    events = []
    for record in results:
        ev = record["ev"]
        events.append(
            EventResponse(
                id=UUID(ev["id"]),
                universe_id=UUID(ev["universe_id"]),
                scene_id=UUID(ev["scene_id"]) if ev.get("scene_id") else None,
                title=ev["title"],
                description=ev.get("description"),
                start_time=_to_native_datetime(ev["start_time"]),
                end_time=_to_native_datetime(ev.get("end_time")),
                magnitude=ev.get("magnitude", 5),
                scope=ev.get("scope", "local"),
                canon_level=ev["canon_level"],
                confidence=ev["confidence"],
                authority=ev["authority"],
                created_at=_to_native_datetime(ev["created_at"]),
                properties=_deserialize_properties(ev.get("properties")),
                entity_ids=[UUID(eid) for eid in record["entity_ids"] if eid],
                source_ids=[UUID(sid) for sid in record["source_ids"] if sid],
                timeline_after=[UUID(aid) for aid in record["timeline_after"] if aid],
                timeline_before=[UUID(bid) for bid in record["timeline_before"] if bid],
                causes=[UUID(cid) for cid in record["causes"] if cid],
            )
        )

    return events


def neo4j_update_event(event_id: UUID, params: EventUpdate) -> EventResponse:
    """
    Update an Event's mutable fields.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        event_id: UUID of the event to update
        params: Update parameters

    Returns:
        EventResponse with updated event data

    Raises:
        ValueError: If event doesn't exist
    """
    client = get_neo4j_client()

    # Verify event exists
    verify_node_exists(client, "Event", event_id)

    # Build SET clause for only provided fields
    set_clauses = []
    update_params: dict[str, Any] = {"id": str(event_id)}

    if params.title is not None:
        set_clauses.append("ev.title = $title")
        update_params["title"] = params.title

    if params.description is not None:
        set_clauses.append("ev.description = $description")
        update_params["description"] = params.description

    if params.start_time is not None:
        set_clauses.append("ev.start_time = datetime($start_time)")
        update_params["start_time"] = params.start_time.isoformat()

    if params.end_time is not None:
        set_clauses.append("ev.end_time = datetime($end_time)")
        update_params["end_time"] = params.end_time.isoformat()

    if params.magnitude is not None:
        set_clauses.append("ev.magnitude = $magnitude")
        update_params["magnitude"] = params.magnitude

    if params.scope is not None:
        set_clauses.append("ev.scope = $scope")
        update_params["scope"] = params.scope.value

    if params.canon_level is not None:
        set_clauses.append("ev.canon_level = $canon_level")
        update_params["canon_level"] = params.canon_level.value

    if params.knowledge_scope is not None:
        set_clauses.append("ev.knowledge_scope = $knowledge_scope")
        update_params["knowledge_scope"] = params.knowledge_scope.value

    if params.confidence is not None:
        set_clauses.append("ev.confidence = $confidence")
        update_params["confidence"] = params.confidence

    if params.properties is not None:
        set_clauses.append("ev.properties = $properties")
        update_params["properties"] = _serialize_properties(params.properties)

    if not set_clauses:
        # No updates, just return current state
        existing_event = neo4j_get_event(event_id)
        if existing_event is None:
            raise ValueError(f"Event {event_id} not found after verification")
        return existing_event

    set_clause = ", ".join(set_clauses)
    update_query = f"""
    MATCH (ev:Event {{id: $id}})
    SET {set_clause}
    RETURN ev
    """

    client.execute_write(update_query, update_params)

    # Retrieve updated event with relationships
    updated_event = neo4j_get_event(event_id)
    if updated_event is None:
        raise ValueError(f"Event {event_id} not found after update")
    return updated_event


def neo4j_delete_event(event_id: UUID, force: bool = False) -> dict[str, Any]:
    """
    Delete an Event node.

    Authority: CanonKeeper only
    Use Case: DL-3

    Args:
        event_id: UUID of the event to delete
        force: If True, allow deletion of canon events. If False, prevent it.

    Returns:
        Dict with deletion status

    Raises:
        ValueError: If event doesn't exist or is canon (when force=False)
    """
    client = get_neo4j_client()

    # Verify event exists
    verify_query = """
    MATCH (ev:Event {id: $id})
    RETURN ev.canon_level as canon_level
    """
    result = client.execute_read(verify_query, {"id": str(event_id)})
    if not result:
        raise ValueError(f"Event {event_id} not found")

    canon_level = result[0]["canon_level"]

    # Prevent deletion of canon events unless force=True
    if canon_level == CanonLevel.CANON.value and not force:
        raise ValueError(
            f"Cannot delete canon event {event_id} without force=True. "
            "Canon events must be explicitly retconned before deletion."
        )

    # Delete event and all relationships
    delete_query = """
    MATCH (ev:Event {id: $id})
    DETACH DELETE ev
    """
    client.execute_write(delete_query, {"id": str(event_id)})

    return {
        "event_id": str(event_id),
        "deleted": True,
        "canon_level": canon_level,
        "forced": force,
    }


# =============================================================================
# AXIOM OPERATIONS
# =============================================================================


def neo4j_create_axiom(params: AxiomCreate) -> AxiomResponse:
    """
    Create an Axiom node in Neo4j linked to its Universe.

    Axioms are ontological world truths ("Magic exists", "The gods are real").
    They are the highest-authority canonical statements about the world.
    Only CanonKeeper may create them.

    Authority: CanonKeeper only
    Use Case: DL-B1 (ingestion → world population)

    Args:
        params: Axiom creation parameters

    Returns:
        AxiomResponse with new axiom_id

    Raises:
        ValueError: If universe_id does not exist
    """
    client = get_neo4j_client()

    # Verify universe exists
    result = client.execute_read(
        "MATCH (u:Universe {id: $uid}) RETURN u.id AS id",
        {"uid": str(params.universe_id)},
    )
    if not result:
        raise ValueError(f"Universe {params.universe_id} not found")

    axiom_id = params.id or uuid4()
    now = datetime.now(UTC)

    create_query = """
    MATCH (u:Universe {id: $universe_id})
    CREATE (a:Axiom {
        id: $id,
        universe_id: $universe_id,
        statement: $statement,
        domain: $domain,
        magnitude: $magnitude,
        scope: $scope,
        canon_level: $canon_level,
        confidence: $confidence,
        authority: $authority,
        source_ref: $source_ref,
        tags: $tags,
        properties: $properties,
        created_at: datetime($created_at)
    })
    CREATE (u)-[:HAS_AXIOM]->(a)
    RETURN a
    """
    client.execute_write(
        create_query,
        {
            "id": str(axiom_id),
            "universe_id": str(params.universe_id),
            "statement": params.statement,
            "domain": params.domain,
            "magnitude": params.magnitude,
            "scope": params.scope.value,
            "canon_level": params.canon_level.value,
            "confidence": params.confidence,
            "authority": params.authority.value,
            "source_ref": params.source_ref or "",
            "tags": params.tags or [],
            "properties": _serialize_properties(params.properties),
            "created_at": now.isoformat(),
        },
    )

    # Link to source nodes (provenance)
    source_ids_out: list[UUID] = []
    if params.source_ids:
        link_query = """
        MATCH (a:Axiom {id: $axiom_id}), (s:Source {id: $source_id})
        CREATE (a)-[:SUPPORTED_BY]->(s)
        """
        for sid in params.source_ids:
            client.execute_write(link_query, {"axiom_id": str(axiom_id), "source_id": str(sid)})
            source_ids_out.append(sid)

    return AxiomResponse(
        id=axiom_id,
        universe_id=params.universe_id,
        statement=params.statement,
        domain=params.domain,
        magnitude=params.magnitude,
        scope=params.scope,
        canon_level=params.canon_level,
        confidence=params.confidence,
        authority=params.authority,
        source_ref=params.source_ref,
        tags=params.tags or [],
        properties=params.properties,
        created_at=now,
        source_ids=source_ids_out,
    )


def neo4j_get_axiom(axiom_id: UUID) -> AxiomResponse | None:
    """
    Get an Axiom node by ID.

    Args:
        axiom_id: UUID of the axiom

    Returns:
        AxiomResponse or None if not found
    """
    client = get_neo4j_client()
    results = client.execute_read(
        """
        MATCH (a:Axiom {id: $id})
        OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(s:Source)
        RETURN a, collect(s.id) AS source_ids
        """,
        {"id": str(axiom_id)},
    )
    if not results:
        return None
    row = results[0]
    a = row["a"]
    return AxiomResponse(
        id=UUID(a["id"]),
        universe_id=UUID(a["universe_id"]),
        statement=a["statement"],
        domain=a["domain"],
        magnitude=a.get("magnitude", 8),
        scope=a.get("scope", "global"),
        canon_level=CanonLevel(a["canon_level"]),
        confidence=a["confidence"],
        authority=AxiomAuthority(a["authority"]),
        source_ref=a.get("source_ref") or None,
        tags=list(a.get("tags", [])),
        properties=_deserialize_properties(a.get("properties")),
        created_at=_to_native_datetime(a["created_at"]),
        source_ids=[UUID(sid) for sid in row["source_ids"] if sid],
    )


def neo4j_list_axioms(filters: AxiomFilter) -> list[AxiomResponse]:
    """
    List Axiom nodes with optional filters.

    Args:
        filters: Filter parameters (universe_id, domain, canon_level)

    Returns:
        List of AxiomResponse objects
    """
    client = get_neo4j_client()

    where_clauses: list[str] = []
    params: dict[str, Any] = {"limit": filters.limit, "offset": filters.offset}

    if filters.universe_id:
        where_clauses.append("a.universe_id = $universe_id")
        params["universe_id"] = str(filters.universe_id)
    if filters.domain:
        where_clauses.append("a.domain = $domain")
        params["domain"] = filters.domain
    if filters.canon_level:
        where_clauses.append("a.canon_level = $canon_level")
        params["canon_level"] = filters.canon_level.value
    if filters.min_magnitude > 1:
        where_clauses.append("a.magnitude >= $min_magnitude")
        params["min_magnitude"] = filters.min_magnitude
    if filters.scope:
        where_clauses.append("a.scope = $scope")
        params["scope"] = filters.scope.value

    where_str = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    query = f"""
    MATCH (a:Axiom)
    {where_str}
    OPTIONAL MATCH (a)-[:SUPPORTED_BY]->(s:Source)
    RETURN a, collect(s.id) AS source_ids
    ORDER BY a.created_at DESC
    SKIP $offset
    LIMIT $limit
    """

    results = client.execute_read(query, params)
    axioms = []
    for row in results:
        a = row["a"]
        axioms.append(
            AxiomResponse(
                id=UUID(a["id"]),
                universe_id=UUID(a["universe_id"]),
                statement=a["statement"],
                domain=a["domain"],
                magnitude=a.get("magnitude", 8),
                scope=a.get("scope", "global"),
                canon_level=CanonLevel(a["canon_level"]),
                confidence=a["confidence"],
                authority=AxiomAuthority(a["authority"]),
                source_ref=a.get("source_ref") or None,
                tags=list(a.get("tags", [])),
                properties=_deserialize_properties(a.get("properties")),
                created_at=_to_native_datetime(a["created_at"]),
                source_ids=[UUID(sid) for sid in row["source_ids"] if sid],
            )
        )
    return axioms


def neo4j_update_axiom(axiom_id: UUID, params: AxiomUpdate) -> AxiomResponse:
    """
    Update an Axiom's mutable fields.

    Authority: CanonKeeper only
    Use Case: DL-B1

    Args:
        axiom_id: UUID of the axiom to update
        params: Update parameters

    Returns:
        AxiomResponse with updated axiom data

    Raises:
        ValueError: If axiom doesn't exist
    """
    client = get_neo4j_client()

    # Verify axiom exists
    verify_node_exists(client, "Axiom", axiom_id)

    # Build SET clause for only provided fields
    set_clauses = []
    update_params: dict[str, Any] = {"id": str(axiom_id)}

    if params.statement is not None:
        set_clauses.append("a.statement = $statement")
        update_params["statement"] = params.statement

    if params.domain is not None:
        set_clauses.append("a.domain = $domain")
        update_params["domain"] = params.domain

    if params.magnitude is not None:
        set_clauses.append("a.magnitude = $magnitude")
        update_params["magnitude"] = params.magnitude

    if params.scope is not None:
        set_clauses.append("a.scope = $scope")
        update_params["scope"] = params.scope.value

    if params.canon_level is not None:
        set_clauses.append("a.canon_level = $canon_level")
        update_params["canon_level"] = params.canon_level.value

    if params.confidence is not None:
        set_clauses.append("a.confidence = $confidence")
        update_params["confidence"] = params.confidence

    if params.tags is not None:
        set_clauses.append("a.tags = $tags")
        update_params["tags"] = params.tags

    if params.properties is not None:
        set_clauses.append("a.properties = $properties")
        update_params["properties"] = _serialize_properties(params.properties)

    if not set_clauses:
        # No updates, just return current state
        existing_axiom = neo4j_get_axiom(axiom_id)
        if existing_axiom is None:
            raise ValueError(f"Axiom {axiom_id} not found after verification")
        return existing_axiom

    set_clause = ", ".join(set_clauses)
    update_query = f"""
    MATCH (a:Axiom {{id: $id}})
    SET {set_clause}
    RETURN a
    """

    client.execute_write(update_query, update_params)

    # Retrieve updated axiom with relationships
    updated_axiom = neo4j_get_axiom(axiom_id)
    if updated_axiom is None:
        raise ValueError(f"Axiom {axiom_id} not found after update")
    return updated_axiom


def neo4j_delete_axiom(axiom_id: UUID, force: bool = False) -> dict[str, Any]:
    """
    Delete an Axiom node.

    Authority: CanonKeeper only
    Use Case: DL-B1

    Args:
        axiom_id: UUID of the axiom to delete
        force: If True, allow deletion of canon axioms. If False, prevent it.

    Returns:
        Dict with deletion status

    Raises:
        ValueError: If axiom doesn't exist or is canon (when force=False)
    """
    client = get_neo4j_client()

    # Verify axiom exists
    verify_query = """
    MATCH (a:Axiom {id: $id})
    RETURN a.canon_level as canon_level
    """
    result = client.execute_read(verify_query, {"id": str(axiom_id)})
    if not result:
        raise ValueError(f"Axiom {axiom_id} not found")

    canon_level = result[0]["canon_level"]

    # Prevent deletion of canon axioms unless force=True
    if canon_level == CanonLevel.CANON.value and not force:
        raise ValueError(
            f"Cannot delete canon axiom {axiom_id} without force=True. "
            "Canon axioms must be explicitly retconned before deletion."
        )

    # Delete axiom and all relationships
    delete_query = """
    MATCH (a:Axiom {id: $id})
    DETACH DELETE a
    """
    client.execute_write(delete_query, {"id": str(axiom_id)})

    return {
        "axiom_id": str(axiom_id),
        "deleted": True,
        "canon_level": canon_level,
        "forced": force,
    }


def neo4j_get_entities_by_names(universe_id: UUID, names: list[str]) -> list[dict[str, Any]]:
    """
    Look up Entity nodes by name within a universe.

    Used by CanonKeeper to fetch existing canon for proposal consistency check.

    Args:
        universe_id: Universe scope
        names: List of entity names to look up

    Returns:
        List of dicts with {id, name, entity_type, description, canon_level}
    """
    if not names:
        return []
    client = get_neo4j_client()
    results = client.execute_read(
        """
        MATCH (e:Entity)
        WHERE e.universe_id = $universe_id AND e.name IN $names
        RETURN e.id AS id, e.name AS name, e.entity_type AS entity_type,
               e.description AS description, e.canon_level AS canon_level
        LIMIT 50
        """,
        {"universe_id": str(universe_id), "names": names},
    )
    return [dict(row) for row in results]
