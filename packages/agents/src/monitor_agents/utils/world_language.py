"""The language a world is written in, named once and passed to every writer (P-8).

LAYER: 2 (agents)

A rule saying "write in the scene's language" left the model to guess it, and
it slipped: an English world change in a Spanish game, a Chinese word in a
narration. The world's language is now judged once, by a model reading the
world's own texts (no word lists: de-heuristic principle), and every signature
that writes for the world receives it as an input.
"""

from __future__ import annotations

import asyncio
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


async def world_language(universe_id: Any) -> str:
    """The language of the world, judged once per world and kept for the process."""
    if not universe_id:
        return UNKNOWN
    key = str(universe_id)
    if key in _known:
        return _known[key]
    from monitor_data.schemas.facts import FactFilter
    from monitor_data.tools.neo4j_tools import neo4j_get_universe, neo4j_list_facts

    from monitor_agents.utils.db_readers import run_sync_read

    try:
        uid = UUID(key)
        universe: Any = await run_sync_read(neo4j_get_universe, uid)
        facts: Any = await run_sync_read(neo4j_list_facts, FactFilter(universe_id=uid, limit=12))
    except Exception as exc:  # noqa: BLE001  # reason: the writers fall back to the rule (in world_language)
        log.warning("world_language.read_failed", universe_id=key, error=str(exc))
        return UNKNOWN
    lines = [_texts(universe)] if universe is not None else []
    lines += [_texts(f) for f in (facts or [])]
    lines = [line for line in lines if line.strip()]
    if not lines:
        return UNKNOWN  # nothing to judge yet; not kept, so a later call judges it

    def _judge() -> str:
        with dspy_context_for("narrator", ModelRole.LIGHT):
            return str(dspy.Predict(WorldLanguageSignature)(texts="\n".join(lines)).language or "").strip()

    try:
        language = (await asyncio.to_thread(_judge)).strip(" .")
    except Exception as exc:  # noqa: BLE001  # reason: the writers fall back to the rule (in world_language)
        log.warning("world_language.judge_failed", universe_id=key, error=str(exc))
        return UNKNOWN
    if not language:
        return UNKNOWN
    _known[key] = language
    log.info("world_language", universe_id=key, language=language)
    return language


__all__ = ["LANGUAGE_DESC", "UNKNOWN", "WorldLanguageSignature", "world_language"]
