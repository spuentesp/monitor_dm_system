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

from typing import Any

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
