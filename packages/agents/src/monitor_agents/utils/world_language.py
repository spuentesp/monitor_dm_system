"""The language a world is written in, named once and passed to every writer (P-8).

LAYER: 2 (agents)

A rule saying "write in the scene's language" left the model to guess it, and
it slipped: an English world change in a Spanish game, a Chinese word in a
narration. The world's language is now judged once, by a model reading the
world's own texts (no word lists: de-heuristic principle), and every signature
that writes for the player or the world receives it as an input.

The world being played is bound once where a flow starts (a turn, the end of
a scene, a GM tool call); the modules read it from there, so a writer deep in
a flow does not need the universe threaded through every call.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Any
from uuid import UUID

import dspy
import structlog
from monitor_data.schemas.llm_config import ModelRole

from monitor_agents.dspy_runtime import dspy_context_for

log = structlog.get_logger()

# When the world has no texts yet, or the judgment fails: the writer is told
# where to look, as the rule did before.
UNKNOWN = "the language of the world's own texts and of the player"

LANGUAGE_DESC = "The language to write every word of the output in. Names of people and places stay as they are."

_known: dict[str, str] = {}
_WORLD: ContextVar[str | None] = ContextVar("monitor_world", default=None)


class WorldLanguageSignature(dspy.Signature):  # type: ignore[misc]
    """Name the language these texts of a fictional world are written in.

    Names of people and places do not count: judge by the sentences.
    """

    texts: str = dspy.InputField(desc="Texts of the world, one per line.")
    language: str = dspy.OutputField(desc="The language's English name, one word, e.g. Spanish.")


def _texts(row: Any) -> str:
    if isinstance(row, dict):
        return str(row.get("statement") or row.get("description") or row.get("name") or "")
    return str(getattr(row, "statement", "") or getattr(row, "description", "") or "")


def bind_world(universe_id: Any) -> None:
    """Make ``universe_id`` the world this flow writes for (its tasks and threads inherit it)."""
    if universe_id:
        _WORLD.set(str(universe_id))


def _read_texts(uid: UUID) -> list[str]:
    from monitor_data.schemas.facts import FactFilter
    from monitor_data.tools.neo4j_tools import neo4j_get_universe, neo4j_list_facts

    universe: Any = neo4j_get_universe(uid)
    facts: Any = neo4j_list_facts(FactFilter(universe_id=uid, limit=12))
    lines = [_texts(universe)] if universe is not None else []
    lines += [_texts(f) for f in (facts or [])]
    return [line for line in lines if line.strip()]


def language_for(universe_id: Any = None) -> str:
    """The language of ``universe_id``, or of the bound world; judged once per world.

    Blocking: call it from a worker thread, as the DSPy modules run.
    """
    key = str(universe_id or _WORLD.get() or "")
    if not key:
        return UNKNOWN
    if key in _known:
        return _known[key]
    try:
        lines = _read_texts(UUID(key))
    except Exception as exc:  # noqa: BLE001  # reason: the writers fall back to the rule (in language_for)
        log.warning("world_language.read_failed", universe_id=key, error=str(exc))
        return UNKNOWN
    if not lines:
        return UNKNOWN  # nothing to judge yet; not kept, so a later call judges it
    try:
        with dspy_context_for("narrator", ModelRole.LIGHT):
            language = str(dspy.Predict(WorldLanguageSignature)(texts="\n".join(lines)).language or "")
    except Exception as exc:  # noqa: BLE001  # reason: the writers fall back to the rule (in language_for)
        log.warning("world_language.judge_failed", universe_id=key, error=str(exc))
        return UNKNOWN
    language = language.strip().strip(" .")
    if not language:
        return UNKNOWN
    _known[key] = language
    log.info("world_language", universe_id=key, language=language)
    return language


async def world_language(universe_id: Any) -> str:
    """Bind ``universe_id`` as the world of this flow and return its language."""
    bind_world(universe_id)
    # With no universe given, the world bound where the flow started.
    return await asyncio.to_thread(language_for, universe_id)


__all__ = [
    "LANGUAGE_DESC",
    "UNKNOWN",
    "WorldLanguageSignature",
    "bind_world",
    "language_for",
    "world_language",
]
