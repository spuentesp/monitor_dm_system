"""Tests for per-turn latency instrumentation (L1, LATENCY_OPTIMIZATION_PLAN.md).

Covers ``turn_latency_target_s`` / ``_record_turn_latency`` and that
``SceneLoop.run`` stamps ``turn_latency_ms`` onto the returned state.

Run:
    cd /path/to/monitor_dm_system && pytest packages/agents/tests/test_scene_loop_latency.py -v
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest


def test_turn_latency_target_defaults_to_40(monkeypatch):
    from monitor_agents.loops.scene_loop import turn_latency_target_s

    monkeypatch.delenv("MONITOR_TURN_LATENCY_TARGET_S", raising=False)
    assert turn_latency_target_s() == 40.0


def test_turn_latency_target_env_override(monkeypatch):
    from monitor_agents.loops.scene_loop import turn_latency_target_s

    monkeypatch.setenv("MONITOR_TURN_LATENCY_TARGET_S", "25")
    assert turn_latency_target_s() == 25.0


@pytest.mark.parametrize("raw", ["", "abc", "-5", "0"])
def test_turn_latency_target_invalid_falls_back_to_default(monkeypatch, raw):
    from monitor_agents.loops.scene_loop import turn_latency_target_s

    monkeypatch.setenv("MONITOR_TURN_LATENCY_TARGET_S", raw)
    assert turn_latency_target_s() == 40.0


def test_record_turn_latency_logs_and_observes_metric(monkeypatch, caplog):
    from monitor_agents.loops.scene_loop import _record_turn_latency
    from monitor_agents.utils.metrics import metrics

    monkeypatch.delenv("MONITOR_TURN_LATENCY_TARGET_S", raising=False)
    metrics.reset()
    scene_id = uuid4()
    with caplog.at_level(logging.INFO, logger="monitor_agents.loops.scene_loop"):
        ms = _record_turn_latency(scene_id, 1.5)
    assert ms == 1500.0
    assert any("SCENE_TURN_MS" in r.getMessage() and "1500ms" in r.getMessage() for r in caplog.records), [
        r.getMessage() for r in caplog.records
    ]
    hist = metrics.get_histogram("scene.turn_ms")
    assert hist is not None and hist.count() == 1 and hist.mean() == 1500.0
    # Under target -> no warning.
    assert not any("TURN_OVER_TARGET" in r.getMessage() for r in caplog.records)


def test_record_turn_latency_warns_over_target(monkeypatch, caplog):
    from monitor_agents.loops.scene_loop import _record_turn_latency

    monkeypatch.setenv("MONITOR_TURN_LATENCY_TARGET_S", "10")
    with caplog.at_level(logging.WARNING, logger="monitor_agents.loops.scene_loop"):
        _record_turn_latency(uuid4(), 12.0)
    assert any("TURN_OVER_TARGET" in r.getMessage() for r in caplog.records)


class TestSceneLoopRunLatency:
    @pytest.mark.asyncio
    async def test_run_stamps_turn_latency_ms(self):
        from monitor_agents.loops.scene_loop import SceneLoop

        scene_id = uuid4()
        expected_state = {
            "scene_id": scene_id,
            "story_id": uuid4(),
            "narrative_text": "...",
            "turns_count": 1,
            "pending_proposals": [],
            "entity_context": [],
            "memory_context": [],
            "previous_turns": [],
            "user_input": "I run",
            "resolution": {"success_level": "success"},
            "scene_complete": False,
            "max_turns": 50,
            "turn_id": None,
        }

        mock_compiled = AsyncMock()
        mock_compiled.ainvoke = AsyncMock(return_value=expected_state)
        mock_saver = MagicMock()
        mock_saver.__enter__ = MagicMock(return_value=mock_saver)
        mock_saver.__exit__ = MagicMock(return_value=False)
        mock_graph = MagicMock()
        mock_graph.compile.return_value = mock_compiled

        loop = SceneLoop.__new__(SceneLoop)
        loop.scene_id = scene_id
        loop.story_id = expected_state["story_id"]
        loop.max_turns = 50
        loop._graph = mock_graph

        with patch("monitor_agents.loops.scene_loop.MongoDBSaver") as mock_cls:
            mock_cls.from_conn_string.return_value = mock_saver
            result = await loop.run(user_input="I run")

        assert isinstance(result["turn_latency_ms"], float)
        assert result["turn_latency_ms"] >= 0.0
        # The state schema carries the channel.
        from monitor_agents.loops.scene_loop import SceneState

        assert "turn_latency_ms" in SceneState.model_fields
