"""The world's language is named once and given to every writer (P-8).

A rule saying "write in the scene's language" left the model to guess it; a
Spanish game got world changes written in English. Each writer now receives
the language as an input.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import dspy
import pytest
from monitor_agents.gm_agent import _GMReActSignature
from monitor_agents.narrator.narrator import NarratorModule, NarratorSignature
from monitor_agents.narrator.scene_recap import SceneRecapModule, SceneRecapSignature
from monitor_agents.simulacrum.simulacrum import (
    CouncilReconcilerSignature,
    OpportunistSimulacrumSignature,
    RealistSimulacrumSignature,
)
from monitor_agents.story.story import StoryLedgerModule, StoryLedgerSignature
from monitor_agents.utils import world_language as wl
from monitor_agents.world_architect.world_architect import WorldArchitectModule, WorldArchitectSignature


@pytest.mark.parametrize(
    "signature",
    [
        NarratorSignature,
        _GMReActSignature,
        SceneRecapSignature,
        OpportunistSimulacrumSignature,
        RealistSimulacrumSignature,
        CouncilReconcilerSignature,
        StoryLedgerSignature,
        WorldArchitectSignature,
    ],
)
def test_every_writer_is_given_the_language(signature: type) -> None:
    assert "language" in signature.input_fields


@pytest.fixture(autouse=True)
def _forget() -> Any:
    wl._known.clear()
    yield
    wl._known.clear()


def _readers(universe: Any, facts: list[Any]) -> Any:
    def fake_read(_uid: Any) -> list[str]:
        return [line for line in [wl._texts(universe) if universe else "", *(wl._texts(f) for f in facts)] if line]

    return patch.object(wl, "_read_texts", fake_read)


def test_the_language_is_judged_from_the_worlds_texts_once() -> None:
    seen: list[str] = []

    class FakePredict:
        def __init__(self, _sig: Any) -> None:
            pass

        def __call__(self, texts: str) -> Any:
            seen.append(texts)
            return dspy.Prediction(language="Spanish.")

    uid = uuid4()
    universe = {"name": "Valle Ui", "description": "Un valle de herreros y contrabandistas."}
    facts = [{"statement": "La campana de Brezal toca el toque de queda."}]
    with (
        _readers(universe, facts),
        patch.object(wl.dspy, "Predict", FakePredict),
        patch.object(wl, "dspy_context_for"),
    ):
        first = asyncio.run(wl.world_language(uid))
        second = asyncio.run(wl.world_language(uid))
    assert first == second == "Spanish"
    assert len(seen) == 1
    assert "Un valle de herreros" in seen[0] and "toque de queda" in seen[0]


def test_a_world_with_no_texts_yet_points_the_writer_to_them() -> None:
    with _readers(None, []):
        assert asyncio.run(wl.world_language(uuid4())) == wl.UNKNOWN
    assert asyncio.run(wl.world_language(None)) == wl.UNKNOWN


def test_a_failed_judgment_points_the_writer_to_the_worlds_texts() -> None:
    def broken(_sig: Any) -> Any:
        raise RuntimeError("provider down")

    with (
        _readers({"description": "Un valle."}, []),
        patch.object(wl.dspy, "Predict", broken),
        patch.object(wl, "dspy_context_for"),
    ):
        assert asyncio.run(wl.world_language(uuid4())) == wl.UNKNOWN
    assert not wl._known  # judged again next time


def test_the_recap_and_the_ledger_pass_the_language_on() -> None:
    got: list[str] = []

    def capture(**kwargs: Any) -> Any:
        got.append(kwargs["language"])
        return dspy.Prediction(recap="r", summary="s")

    with (
        patch("monitor_agents.narrator.scene_recap.dspy_context_for"),
        patch("monitor_agents.story.story.dspy_context_for"),
        patch("monitor_agents.narrator.narrator.dspy_context_for"),
    ):
        recap = SceneRecapModule()
        recap.write = capture
        recap.forward(turns="PLAYER: hola", language="Spanish")
        ledger = StoryLedgerModule()
        ledger.write = capture
        ledger.forward(scene_turns="t", previous_ledger="p", agenda_moves="m", scene_time="x", language="Spanish")
        narrator = NarratorModule()
        narrator.generate = capture
        narrator.forward(
            tone_context="",
            game_system_context="",
            scene_context="",
            profile_context="",
            memory_context="",
            prior_turns="",
            player_action="",
            resolution_summary="",
        )
    assert got == ["Spanish", "Spanish", wl.UNKNOWN]


def test_the_opportunist_and_the_realist_propose_side_by_side() -> None:
    """Neither reads the other's move, so the council does not wait for one to finish (M-36)."""
    from monitor_agents.simulacrum.agent import SimulacrumAgent

    active: list[int] = []
    peak = [0]
    lock = threading.Lock()
    languages: list[str] = []

    def member(**kwargs: Any) -> Any:
        languages.append(kwargs["language"])
        with lock:
            active.append(1)
            peak[0] = max(peak[0], len(active))
        time.sleep(0.3)
        with lock:
            active.pop()
        return dspy.Prediction(proposed_move="mueve", reasoning="r")

    def reconcile(**kwargs: Any) -> Any:
        languages.append(kwargs["language"])
        return dspy.Prediction(
            final_decision="La Guardia cierra el puerto.",
            change_type="create_fact",
            clock_tick=0,
            summary="cierra el puerto",
            magnitude=3,
        )

    agent = SimulacrumAgent()
    agent._opportunist = member
    agent._realist = member
    agent._reconciler = reconcile

    async def tool(name: str, _args: dict[str, Any]) -> Any:
        if name == "neo4j_list_agendas":
            return [{"id": str(uuid4()), "title": "Cerrar el puerto", "owner_name": "Inés Calder"}]
        return [{"name": "Brezal", "entity_type": "location"}]

    async def spanish(_u: Any) -> str:
        return "Spanish"

    with (
        patch.object(agent, "call_tool", tool),
        patch("monitor_agents.simulacrum.agent.world_language", spanish),
        patch("monitor_agents.simulacrum.agent.dspy_context_for"),
    ):
        moves = asyncio.run(
            agent.run_world_tick(
                universe_id=uuid4(), current_time=datetime(1420, 3, 20, tzinfo=UTC), recent_high_impact_events=[]
            )
        )
    assert peak[0] == 2
    assert languages == ["Spanish"] * 3
    assert moves


def test_the_ledger_is_asked_to_name_a_death_plainly() -> None:
    """A ledger said "the blacksmith's body" and the GM's lookup did not tell who died (P-8)."""
    desc = StoryLedgerSignature.output_fields["summary"].json_schema_extra["desc"]
    assert "say plainly who died" in desc


def test_the_world_architect_passes_the_language_on() -> None:
    """A Chinese word turned up in the world architect's reply to a Spanish world (P-8)."""
    got: list[str] = []

    def capture(**kwargs: Any) -> Any:
        got.append(kwargs["language"])
        return dspy.Prediction(response="r", extracted_proposals="[]")

    with patch("monitor_agents.world_architect.world_architect.dspy_context_for"):
        architect = WorldArchitectModule()
        architect.respond = capture
        architect.forward(user_message="Crea un valle", conversation_history="", world_state_summary="{}", language="Spanish")
        architect.forward(user_message="Crea un valle", conversation_history="", world_state_summary="{}")
    assert got == ["Spanish", wl.UNKNOWN]



# Signatures that do not write prose for the player or the world: they
# extract from a source text (its language is the source's), judge, or
# return labels, numbers or JSON of names.
_EXEMPT_MODULES = ("monitor_agents.analyzer.", "monitor_agents.book_decomposition.")
_EXEMPT = {
    "canonkeeper.canonkeeper.CanonKeeperReasoningSignature",
    "canonkeeper.canonkeeper.PolicyCheckSignature",
    "canonkeeper.verification.EndedTieSignature",
    "canonkeeper.verification.OffscreenMoveSignature",
    "character_creator.character_creation.AttributeAssignmentSignature",
    "character_creator.character_creation.SkillSelectionSignature",
    "character_creator.text_matching.OptionMatchSignature",
    "context_assembly.context_assembly.QueryFormulationSignature",
    "gm_agent._GMSignatureExtract",  # unused: ReAct builds its extract step from _GMReActSignature
    "indexer.lorebook.LorebookKeywordExtractionSignature",
    "ingestion.session_ingest.SessionListenerSignature",
    "narrator.narrator.CompatSignature",
    "npc_scene_generator.npc_scene_generator.NPCSceneGeneratorSignature",  # unused
    "npc_scene_generator.npc_scene_generator.ScenePromptSignature",  # unused
    "npc_voice.npc_voice.NPCIntentSignature",
    "story.story.StoryTimeSeedSignature",
    "utils.world_language.WorldLanguageSignature",
    "world_seed.signatures.WorldStartEstimateSignature",
}


def test_every_signature_that_writes_is_given_the_language() -> None:
    """The world architect was missed once because nothing listed the writers (P-8)."""
    import importlib
    import inspect
    import pkgutil

    import monitor_agents

    missing = []
    for info in pkgutil.walk_packages(monitor_agents.__path__, "monitor_agents."):
        if info.name.startswith(_EXEMPT_MODULES):
            continue
        module = importlib.import_module(info.name)
        for name, obj in vars(module).items():
            if inspect.isclass(obj) and issubclass(obj, dspy.Signature) and obj.__module__ == module.__name__:
                key = f"{module.__name__.removeprefix('monitor_agents.')}.{name}"
                if key not in _EXEMPT and "language" not in obj.input_fields:
                    missing.append(key)
    assert not missing


def test_a_module_deep_in_a_flow_writes_in_the_bound_worlds_language() -> None:
    """The world is bound where the flow starts; a writer in a worker thread reads it."""
    uid = str(uuid4())
    wl._known[uid] = "Spanish"

    async def flow() -> str:
        wl.bind_world(uid)
        return await asyncio.to_thread(wl.language_for)

    assert asyncio.run(flow()) == "Spanish"
    assert wl.language_for() == wl.UNKNOWN  # nothing bound outside that flow
