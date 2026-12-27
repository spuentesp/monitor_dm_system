"""What the Narrator reports as changed by a turn, in the shape canon can hold.

LAYER: 2 (agents)

The Narrator used to report changes as free text (``"npc_death": "Tomás died"``).
Nothing could apply that to the graph, so a death in the fiction left the
character alive in the world. This module is the contract between the two: the
Narrator says *which entity* changed and *how*, with a closed vocabulary, and
``CanonKeeper._commit_world_change`` applies it.

Anything that does not fit the contract keeps its sentence and becomes a plain
fact. It is never guessed into a structural change.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import json_repair
from monitor_data.schemas.relationships import RelationshipType, StateTag

from monitor_agents.utils.language_rule import WORLD_LANGUAGE_RULE

logger = logging.getLogger(__name__)

WORLD_CHANGE = "world_change"

# Relationships of which an entity has one at a time, and the end that is
# unique: a thing has one owner, and is in one place.
EXCLUSIVE_END: dict[str, str] = {"OWNS": "to", "LOCATED_IN": "from"}

_STATE_TAGS = frozenset(tag.value for tag in StateTag)
_REL_TYPES = frozenset(rel.value for rel in RelationshipType)
_ARTICLES = frozenset({"the", "a", "an", "el", "la", "los", "las", "un", "una"})

# Changes a person accepts in the review queue and that are then true in the
# world. Pack and ingestion proposals are not here: they have their own commit.
REVIEWED_CHANGES = frozenset({WORLD_CHANGE, "session_log_fact", "capture_candidate_fact", "world_clock_deadline"})

STATE_TAGS_DESC = (
    f"State tags, use no others: {', '.join(tag.value for tag in StateTag)}. "
    "'destroyed' and 'damaged' are for places and objects."
)
RELATIONSHIPS_DESC = (
    "Relationship types: OWNS (owner OWNS thing; a thing taken or given is OWNS from its new "
    "owner), LOCATED_IN (someone or something LOCATED_IN place), ALLIED_WITH, HOSTILE_TO, "
    "MEMBER_OF, LEADS, WORKS_FOR, KNOWS. Use ended=true when the relationship stops being true."
)


def _changes_desc(what: str, names: str) -> str:
    return (
        f"JSON array of the changes {what} made true in the world and that still matter "
        "after the scene: deaths, injuries, destruction, things changing hands, people moving, "
        "alliances made or broken, facts learned. [] if none. Report ONLY what it states "
        "as done. Never report an attempt that failed, a threat, a plan, a lie or a rumour as if it "
        "had happened. Report each change once, and not again if prior turns already established it.\n"
        "Each item: {"
        f'"summary": one full sentence stating the new truth ({WORLD_LANGUAGE_RULE}), '
        f'"entities": [exact names, as written in {names}, of everyone and everything it is about], '
        '"state": {"entity": name, "add_tags": [], "remove_tags": []} or null, '
        '"relationship": {"from": name, "type": TYPE, "to": name, "ended": true|false} or null}.\n'
        f"{STATE_TAGS_DESC}\n{RELATIONSHIPS_DESC}"
    )


WORLD_CHANGES_DESC = _changes_desc("this narration", "WORLD NOW")
ENTRY_CHANGES_DESC = _changes_desc("this entry", "known_entities")


def entity_key(name: Any) -> str:
    """Name to compare entities by: case and a leading article do not matter."""
    words = str(name or "").strip().casefold().split()
    return " ".join(words[1:] if len(words) > 1 and words[0] in _ARTICLES else words)


def _tags(raw: Any) -> list[str]:
    values = raw if isinstance(raw, list) else []
    return list(dict.fromkeys(t for t in (str(v).strip().lower() for v in values) if t in _STATE_TAGS))


def parse_world_change(item: dict[str, Any]) -> dict[str, Any] | None:
    """One Narrator item as a proposal, or ``None`` if it says nothing."""
    raw_content = item.get("content")
    content: dict[str, Any] = raw_content if isinstance(raw_content, dict) else {}
    described = raw_content if isinstance(raw_content, str) else content.get("statement")
    statement = str(item.get("summary") or described or "").strip()[:2000]
    if not statement:
        return None

    raw_names = item.get("entities")
    names = [str(n).strip() for n in raw_names if str(n or "").strip()] if isinstance(raw_names, list) else []

    state = item.get("state")
    parsed_state: dict[str, Any] | None = None
    if isinstance(state, dict) and str(state.get("entity") or "").strip():
        add, remove = _tags(state.get("add_tags")), _tags(state.get("remove_tags"))
        if add or remove:
            parsed_state = {"entity": str(state["entity"]).strip(), "add_tags": add, "remove_tags": remove}
            names.append(parsed_state["entity"])

    rel = item.get("relationship")
    parsed_rel: dict[str, Any] | None = None
    if isinstance(rel, dict):
        source, target = str(rel.get("from") or "").strip(), str(rel.get("to") or "").strip()
        rel_type = str(rel.get("type") or "").strip().upper()
        if source and target and rel_type in _REL_TYPES:
            parsed_rel = {"from": source, "type": rel_type, "to": target, "ended": rel.get("ended") is True}
            names += [source, target]

    unique = {entity_key(name): name for name in reversed(names)}
    return {
        "proposal_type": WORLD_CHANGE,
        "change_type": "state_change" if parsed_state else "relationship" if parsed_rel else "fact",
        "summary": statement,
        "content": {
            "statement": statement,
            "entities": list(reversed(unique.values())),
            "state": parsed_state,
            "relationship": parsed_rel,
        },
    }


def read_array(text: str) -> list[Any]:
    """The JSON array in a model's text, repaired when it is malformed.

    One stray quote used to discard every change of the turn.
    """
    start, end = text.find("["), text.rfind("]")
    if start < 0:
        return []
    try:
        parsed = json.loads(text[start : end + 1])
    except ValueError:
        repaired = json_repair.loads(text[start:])
        parsed = repaired if isinstance(repaired, list) else []
        logger.warning("world changes: malformed JSON, %s item(s) recovered", len(parsed))
    return parsed if isinstance(parsed, list) else []


def parse_changes(raw: Any) -> list[dict[str, Any]]:
    """The contents of a JSON array of changes, as a model wrote it."""
    items = read_array(raw) if isinstance(raw, str) else raw if isinstance(raw, list) else []
    parsed = [parse_world_change(item) for item in items if isinstance(item, dict)]
    return [change["content"] for change in parsed if change]


__all__ = [
    "ENTRY_CHANGES_DESC",
    "EXCLUSIVE_END",
    "RELATIONSHIPS_DESC",
    "REVIEWED_CHANGES",
    "STATE_TAGS_DESC",
    "WORLD_CHANGE",
    "WORLD_CHANGES_DESC",
    "entity_key",
    "parse_changes",
    "parse_world_change",
    "read_array",
]
