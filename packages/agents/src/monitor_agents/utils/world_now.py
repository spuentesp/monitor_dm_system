"""How the world stands now, in words, for the prompts (P-8, DL-14)."""

from __future__ import annotations

from typing import Any


def describe_world(rows: list[dict[str, Any]]) -> str:
    """The rows of ``neo4j_world_now`` in one line: name, type, state, owner and place."""
    entries = []
    for row in rows:
        notes = [
            *(["the player's character"] if row.get("is_player") else []),
            *(row.get("state_tags") or []),
            *([f"owned by {row['owner']}"] if row.get("owner") else []),
            *([f"in {row['location']}"] if row.get("location") else []),
        ]
        entries.append(f"{row['name']} ({'; '.join([str(row.get('entity_type') or 'entity'), *notes])})")
    return " | ".join(entries)
