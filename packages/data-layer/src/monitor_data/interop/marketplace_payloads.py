"""
Allowlist sanitizers for marketplace payloads (MP-10, MP-11).

LAYER: 1 (data-layer)

Every payload is rebuilt from explicitly named fields; nothing is copied by
dumping a document. That keeps ids (owner, universe, entity, document, job),
private GM notes, memories, conversations and storage keys out of what other
users can read. The same functions run again on import, so a stored payload
that somehow carries extra keys is stripped a second time.
"""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import UUID

from monitor_data.schemas.base import CanonLevel, EntityType, KnowledgeScope, SimulationScope
from monitor_data.schemas.facts import FactType
from monitor_data.schemas.relationships import RelationshipCategory, RelationshipType

# chara_card_v2 ``data`` fields a listing may carry. ``creator_notes`` is
# deliberately absent: our card export fills it from the private ``gm_notes``.
_CARD_TEXT_FIELDS: dict[str, int] = {
    "name": 200,
    "description": 20000,
    "personality": 8000,
    "scenario": 8000,
    "first_mes": 8000,
    "mes_example": 8000,
}

# Lorebook entry keys (SillyTavern world-info + CCv2 character_book) that are
# content or behaviour, never internal ids.
_BOOK_ENTRY_FIELDS: frozenset[str] = frozenset(
    {
        "keys",
        "keysecondary",
        "secondary_keys",
        "content",
        "comment",
        "name",
        "constant",
        "selective",
        "selectiveLogic",
        "order",
        "insertion_order",
        "position",
        "disable",
        "enabled",
        "probability",
        "useProbability",
        "depth",
        "group",
        "groupOverride",
        "caseSensitive",
        "matchWholeWords",
        "excludeRecursion",
        "preventRecursion",
        "delay",
        "cooldown",
        "sticky",
        "addMemo",
        "displayIndex",
        "vectorized",
    }
)
_BOOK_FIELDS: tuple[str, ...] = ("scan_depth", "token_budget", "recursive_scanning")
_MAX_BOOK_ENTRIES = 500

# Character-template fields (no gm_notes, ids, owner or portrait).
_TEMPLATE_TEXT_FIELDS: dict[str, int] = {
    "name": 200,
    "concept": 2000,
    "personality": 4000,
    "voice": 2000,
    "first_message": 8000,
}
_MAX_BEATS = 50


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _json_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _clean_entry(entry: dict[str, Any], index: int) -> dict[str, Any]:
    out: dict[str, Any] = {"id": index}
    for key in _BOOK_ENTRY_FIELDS:
        if key not in entry:
            continue
        value = entry[key]
        if isinstance(value, list):
            out[key] = [str(v)[:200] for v in value if _json_scalar(v)][:100]
        elif key == "content":
            out[key] = _text(value, 20000)
        elif _json_scalar(value):
            out[key] = value[:2000] if isinstance(value, str) else value
    return out


def _clean_book(book: Any) -> dict[str, Any] | None:
    if not isinstance(book, dict):
        return None
    entries_raw = book.get("entries")
    if isinstance(entries_raw, dict):  # SillyTavern world-info keyed by uid
        entries_raw = list(entries_raw.values())
    if not isinstance(entries_raw, list):
        entries_raw = []
    entries = [
        _clean_entry(entry, index)
        for index, entry in enumerate(e for e in entries_raw[:_MAX_BOOK_ENTRIES] if isinstance(e, dict))
    ]
    out: dict[str, Any] = {
        "name": _text(book.get("name"), 200),
        "description": _text(book.get("description"), 2000),
        "entries": entries,
    }
    for key in _BOOK_FIELDS:
        if _json_scalar(book.get(key)) and book.get(key) is not None:
            out[key] = book[key]
    return out


def sanitize_character_card(card: dict[str, Any]) -> dict[str, Any]:
    """Return a chara_card_v2 dict carrying only portable character content.

    Accepts v2/v3 cards (fields under ``data``) and flat v1 cards.
    Raises ValueError when the card has no character name.
    """
    data = card.get("data") if isinstance(card.get("data"), dict) else card
    if not isinstance(data, dict):
        raise ValueError("Card has no readable fields.")
    clean: dict[str, Any] = {key: _text(data.get(key), limit) for key, limit in _CARD_TEXT_FIELDS.items()}
    if not clean["name"]:
        raise ValueError("Card has no character name.")
    clean["creator_notes"] = ""
    clean["system_prompt"] = ""
    clean["post_history_instructions"] = ""
    clean["tags"] = [str(t)[:40] for t in (data.get("tags") or []) if _json_scalar(t)][:12]
    clean["alternate_greetings"] = [
        _text(g, 8000) for g in (data.get("alternate_greetings") or []) if isinstance(g, str)
    ][:10]
    clean["creator"] = "MONITOR marketplace"
    clean["character_version"] = _text(data.get("character_version"), 40) or "1.0"
    clean["character_book"] = _clean_book(data.get("character_book"))
    return {"spec": "chara_card_v2", "spec_version": "2.0", "data": clean}


def sanitize_character_template(template: dict[str, Any]) -> dict[str, Any]:
    """Return the portable fields of a character template.

    Raises ValueError when the template has no name.
    """
    clean: dict[str, Any] = {key: _text(template.get(key), limit) for key, limit in _TEMPLATE_TEXT_FIELDS.items()}
    if not clean["name"]:
        raise ValueError("Template has no name.")
    beats = template.get("backstory_beats") or []
    clean["backstory_beats"] = [_text(b, 1000) for b in beats if isinstance(b, str) and b.strip()][:_MAX_BEATS]
    return clean


# ---------------------------------------------------------------------------
# Worlds
# ---------------------------------------------------------------------------

WORLD_FORMAT = "monitor.world.v1"
_MAX_ENTITIES = 2000
_MAX_FACTS = 5000
_MAX_AXIOMS = 500
_MAX_RELATIONSHIPS = 5000
_MAX_PROPERTIES_JSON = 8000
# Committed items often carry ``proposed`` (see world_export); only these are excluded.
_EXCLUDED_LEVELS = {CanonLevel.RETCONNED.value, CanonLevel.PLAYER_KNOWLEDGE.value}
_KNOWN_LEVELS = {level.value for level in CanonLevel}

# Property keys that name internal references rather than content.
_INTERNAL_KEY = re.compile(
    r"(^|_)(id|ids|ref|refs|uuid)$|^(owner|universe|multiverse|source|evidence|snippet|scene|story|"
    r"session|job|document|storage|minio|asset|created|updated)",
    re.IGNORECASE,
)


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _clean_value(value: Any, depth: int = 0) -> Any:
    """Keep JSON content; drop UUID-shaped strings and anything too deep."""
    if depth > 4:
        return None
    if isinstance(value, str):
        return None if _is_uuid(value.strip()) else value[:4000]
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, list):
        cleaned = [_clean_value(v, depth + 1) for v in value[:100]]
        return [v for v in cleaned if v is not None]
    if isinstance(value, dict):
        return _clean_properties(value, depth + 1)
    return None


def _clean_properties(props: Any, depth: int = 0) -> dict[str, Any]:
    """Content-only properties: drop internal-reference keys and UUID values."""
    if isinstance(props, str):
        try:
            props = json.loads(props)
        except (json.JSONDecodeError, TypeError):
            return {}
    if not isinstance(props, dict):
        return {}
    out: dict[str, Any] = {}
    for key, value in props.items():
        name = str(key)[:100]
        if _INTERNAL_KEY.search(name):
            continue
        cleaned = _clean_value(value, depth)
        if cleaned is not None:
            out[name] = cleaned
    if len(json.dumps(out, default=str)) > _MAX_PROPERTIES_JSON:
        return {}
    return out


def _enum_value(enum: Any, value: Any, default: Any) -> str:
    try:
        return str(enum(str(value).strip().lower() if enum is not RelationshipType else str(value).strip()).value)
    except ValueError:
        return str(default.value)


def _int(value: Any, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def build_world_payload(export: dict[str, Any]) -> dict[str, Any]:
    """Turn ``neo4j_export_world_canon`` rows into a payload without internal ids.

    Entities get payload-local refs (``e0``, ``e1``…); facts, instances and
    relationships point at refs, never at entity ids. Raises ValueError when
    the export has no universe.
    """
    universe = export.get("universe")
    if not universe:
        raise ValueError("World not found.")
    ref_of: dict[str, str] = {}
    raw_entities = [e for e in export.get("entities") or [] if isinstance(e, dict)][:_MAX_ENTITIES]
    for index, entity in enumerate(raw_entities):
        if entity.get("id"):
            ref_of[str(entity["id"])] = f"e{index}"
    entities = []
    for index, entity in enumerate(raw_entities):
        entities.append(
            {
                "ref": f"e{index}",
                "name": entity.get("name"),
                "entity_type": entity.get("entity_type"),
                "sub_type": entity.get("sub_type"),
                "is_archetype": entity.get("is_archetype"),
                "description": entity.get("description"),
                "properties": entity.get("properties"),
                "state_tags": entity.get("state_tags"),
                "canon_level": entity.get("canon_level"),
                "archetype_ref": ref_of.get(str(entity.get("archetype_id") or "")),
            }
        )
    facts = [
        {
            "statement": fact.get("statement"),
            "fact_type": fact.get("fact_type"),
            "magnitude": fact.get("magnitude"),
            "scope": fact.get("scope"),
            "canon_level": fact.get("canon_level"),
            "knowledge_scope": fact.get("knowledge_scope"),
            "entity_refs": [ref_of[str(eid)] for eid in fact.get("entity_ids") or [] if str(eid) in ref_of],
        }
        for fact in (export.get("facts") or [])[:_MAX_FACTS]
        if isinstance(fact, dict)
    ]
    axioms = [
        {"statement": axiom.get("statement"), "domain": axiom.get("domain"), "confidence": axiom.get("confidence")}
        for axiom in (export.get("axioms") or [])[:_MAX_AXIOMS]
        if isinstance(axiom, dict)
    ]
    relationships = [
        {
            "from_ref": ref_of.get(str(rel.get("from_id"))),
            "to_ref": ref_of.get(str(rel.get("to_id"))),
            "type": rel.get("type"),
            "properties": rel.get("properties"),
        }
        for rel in (export.get("relationships") or [])[:_MAX_RELATIONSHIPS]
        if isinstance(rel, dict)
    ]
    return clean_world_payload(
        {
            "format": WORLD_FORMAT,
            "universe": {key: universe.get(key) for key in ("name", "description", "genre", "tone", "tech_level")},
            "entities": entities,
            "facts": facts,
            "axioms": axioms,
            "relationships": relationships,
        }
    )


def clean_world_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and allowlist a world payload (run on publish and again on import).

    Invalid items are dropped rather than failing the whole world: an entity
    without a name, a fact without a statement, a relationship whose ends are
    not in the payload or whose type is not a known relationship type.
    Raises ValueError when the payload is not a world payload.
    """
    if not isinstance(payload, dict) or payload.get("format") != WORLD_FORMAT:
        raise ValueError("Not a world listing.")
    raw_universe = payload.get("universe")
    universe: dict[str, Any] = raw_universe if isinstance(raw_universe, dict) else {}
    out_universe = {
        "name": _text(universe.get("name"), 200) or "Imported world",
        "description": _text(universe.get("description"), 2000),
        "genre": _text(universe.get("genre"), 100),
        "tone": _text(universe.get("tone"), 100),
        "tech_level": _text(universe.get("tech_level"), 100),
    }

    entities: list[dict[str, Any]] = []
    refs: set[str] = set()
    for entity in (payload.get("entities") or [])[:_MAX_ENTITIES]:
        if not isinstance(entity, dict):
            continue
        ref = _text(entity.get("ref"), 20)
        name = _text(entity.get("name"), 200)
        if not ref or not name or ref in refs:
            continue
        level = str(entity.get("canon_level") or CanonLevel.CANON.value)
        if level in _EXCLUDED_LEVELS or level not in _KNOWN_LEVELS:
            continue
        is_archetype = bool(entity.get("is_archetype"))
        refs.add(ref)
        entities.append(
            {
                "ref": ref,
                "name": name,
                "entity_type": _enum_value(EntityType, entity.get("entity_type"), EntityType.CONCEPT),
                "sub_type": _text(entity.get("sub_type"), 100) or None,
                "is_archetype": is_archetype,
                "description": _text(entity.get("description"), 2000),
                "properties": _clean_properties(entity.get("properties")),
                "state_tags": []
                if is_archetype
                else [_text(t, 100) for t in entity.get("state_tags") or [] if isinstance(t, str) and t.strip()][:50],
                "canon_level": level,
                "archetype_ref": _text(entity.get("archetype_ref"), 20) or None,
            }
        )
    archetype_refs = {e["ref"] for e in entities if e["is_archetype"]}
    for entity in entities:
        if entity["is_archetype"] or entity["archetype_ref"] not in archetype_refs:
            entity["archetype_ref"] = None

    facts = []
    for fact in (payload.get("facts") or [])[:_MAX_FACTS]:
        if not isinstance(fact, dict):
            continue
        statement = _text(fact.get("statement"), 2000)
        level = str(fact.get("canon_level") or CanonLevel.CANON.value)
        if not statement or level in _EXCLUDED_LEVELS or level not in _KNOWN_LEVELS:
            continue
        facts.append(
            {
                "statement": statement,
                "fact_type": _enum_value(FactType, fact.get("fact_type"), FactType.STATE),
                "magnitude": _int(fact.get("magnitude"), 1, 10, 1),
                "scope": _enum_value(SimulationScope, fact.get("scope"), SimulationScope.LOCAL),
                "canon_level": level,
                "knowledge_scope": _enum_value(KnowledgeScope, fact.get("knowledge_scope"), KnowledgeScope.WORLD)
                if fact.get("knowledge_scope")
                else None,
                "entity_refs": [r for r in (fact.get("entity_refs") or []) if isinstance(r, str) and r in refs][:50],
            }
        )

    axioms = []
    for axiom in (payload.get("axioms") or [])[:_MAX_AXIOMS]:
        if not isinstance(axiom, dict):
            continue
        statement = _text(axiom.get("statement"), 500)
        if not statement:
            continue
        raw_confidence: Any = axiom.get("confidence")
        try:
            confidence = max(0.0, min(1.0, float(raw_confidence if raw_confidence is not None else 0.9)))
        except (TypeError, ValueError):
            confidence = 0.9
        axioms.append(
            {"statement": statement, "domain": _text(axiom.get("domain"), 100) or "general", "confidence": confidence}
        )

    relationships = []
    for rel in (payload.get("relationships") or [])[:_MAX_RELATIONSHIPS]:
        if not isinstance(rel, dict):
            continue
        from_ref, to_ref = rel.get("from_ref"), rel.get("to_ref")
        if from_ref not in refs or to_ref not in refs:
            continue
        try:
            rel_type = RelationshipType(str(rel.get("type") or "").strip().upper()).value
        except ValueError:
            continue
        props = _clean_properties(rel.get("properties"))
        category = props.pop("category", None)
        try:
            category = RelationshipCategory(str(category)).value if category else None
        except ValueError:
            category = None
        relationships.append(
            {"from_ref": from_ref, "to_ref": to_ref, "type": rel_type, "category": category, "properties": props}
        )

    return {
        "format": WORLD_FORMAT,
        "universe": out_universe,
        "entities": entities,
        "facts": facts,
        "axioms": axioms,
        "relationships": relationships,
    }


def world_payload_counts(payload: dict[str, Any]) -> dict[str, int]:
    """Item counts shown on a listing and in the publish preview."""
    return {key: len(payload.get(key) or []) for key in ("entities", "facts", "axioms", "relationships")}
