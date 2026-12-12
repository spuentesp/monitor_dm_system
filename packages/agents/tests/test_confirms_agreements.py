"""Session Zero confirmation is judged, not matched against a phrase list.

Live Play 2026-12-01: "Yes, that's all fine. Let's begin." was not in the
phrase list, so the agreements loop took it as a revision and re-presented
the summary on every turn after it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from monitor_agents.loops.preplay_support import confirms_agreements

_AGREEMENTS = {"story_premise": "Smugglers in Saltmarsh", "tone": "grim", "lines": []}


@pytest.mark.asyncio
async def test_command_phrase_confirms_without_a_model_call() -> None:
    judge = AsyncMock(return_value=False)
    with patch("monitor_agents.session_zero.judge_agreement_reply", judge):
        assert await confirms_agreements("begin story", _AGREEMENTS) is True
    judge.assert_not_awaited()


@pytest.mark.asyncio
async def test_natural_acceptance_is_judged_and_confirms() -> None:
    judge = AsyncMock(return_value=True)
    with patch("monitor_agents.session_zero.judge_agreement_reply", judge):
        assert await confirms_agreements("Yes, that's all fine. Let's begin.", _AGREEMENTS) is True
    kwargs = judge.await_args.kwargs
    assert kwargs["reply"] == "Yes, that's all fine. Let's begin."
    assert "Smugglers in Saltmarsh" in kwargs["agreements_summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [False, None])
async def test_change_request_or_no_judgment_stays_a_revision(verdict: bool | None) -> None:
    with patch("monitor_agents.session_zero.judge_agreement_reply", AsyncMock(return_value=verdict)):
        assert await confirms_agreements("Make it less grim, more hopeful.", _AGREEMENTS) is False


@pytest.mark.asyncio
async def test_ooc_block_is_never_a_confirmation() -> None:
    judge = AsyncMock(return_value=True)
    with patch("monitor_agents.session_zero.judge_agreement_reply", judge):
        assert await confirms_agreements("((what does veil mean?))", _AGREEMENTS) is False
    judge.assert_not_awaited()
