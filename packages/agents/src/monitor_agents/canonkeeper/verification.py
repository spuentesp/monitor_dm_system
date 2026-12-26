"""
DSPy modules for verification and contradiction detection.

LAYER: 2 (agents)
IMPORTS FROM: dspy
CALLED BY: CanonKeeper, PlotHookAgent
"""

from __future__ import annotations

import re

from typing import Any
import dspy
from monitor_agents.utils.world_language import LANGUAGE_DESC, language_for


class ContradictionSignature(dspy.Signature):  # type: ignore[misc]
    """Check if a new fact contradicts established context."""

    context = dspy.InputField(desc="Established facts and lore that are considered canon.")
    new_fact = dspy.InputField(desc="The new fact to verify against the context.")
    language: str = dspy.InputField(desc=LANGUAGE_DESC)
    has_contradiction = dspy.OutputField(desc="Boolean: True if the new fact contradicts the context, False otherwise.")
    explanation = dspy.OutputField(
        desc="If has_contradiction is True, explain why. If False, explain why it's consistent."
    )


class ContradictionModule(dspy.Module):  # type: ignore[misc]
    """
    Detect contradictions between a new fact and established context.

    Uses ChainOfThought reasoning for more reliable detection.
    """

    def __init__(self) -> None:
        super().__init__()
        self.verify = dspy.ChainOfThought(ContradictionSignature)

    def forward(self, context: str, new_fact: str) -> dict[str, Any]:
        from monitor_data.schemas.llm_config import ModelRole

        from monitor_agents.dspy_runtime import dspy_context_for

        with dspy_context_for("canonkeeper", ModelRole.HEAVY):
            result = self.verify(language=language_for(), context=context, new_fact=new_fact)
        # Parse boolean from string output
        has_contradiction = str(result.has_contradiction).strip().lower() in (
            "true",
            "yes",
            "1",
        )
        return {
            "has_contradiction": has_contradiction,
            "explanation": result.explanation,
        }


class OffscreenMoveSignature(dspy.Signature):  # type: ignore[misc]
    """Judge whether an off-screen move is impossible in the world as it stands now.

    A move is impossible only when it needs something the world denies: someone
    dead, captured or gone acting freely; a destroyed place used as if whole; a
    thing used or given by someone who no longer has it; someone in two places
    at once; something that breaks a law of the world (such as bringing back
    the dead where nothing does); or deciding what the player's character
    does, says or feels.

    Everything else is possible. A plan, an intention, a rumour, a threat, a
    preparation, a change of course, an escalation, or a move that continues,
    adjusts or replaces an earlier move of the same side is possible. A detail
    the facts do not mention is new information, not a contradiction. A move
    that only reacts to someone's death, capture or loss is possible. Watching,
    following, hunting, threatening or plotting against the player's character
    is possible: only stating what that character does, says or feels is not.
    """

    world_now = dspy.InputField(
        desc="The laws of the world, how everyone and everything stands right now, and the established facts."
    )
    move = dspy.InputField(desc="The off-screen move a faction or character makes next.")
    impossible = dspy.OutputField(desc="Boolean: True only if the move needs something the world denies.")
    reason = dspy.OutputField(desc="If impossible, the fact of the world it denies. Otherwise empty.")


class OffscreenMoveModule(dspy.Module):  # type: ignore[misc]
    """Gate for unreviewed off-screen moves (P-1, DL-14).

    The general contradiction check read a refinement of an earlier plan as a
    conflict and dropped moves the world needed to go on.
    """

    def __init__(self) -> None:
        super().__init__()
        self.judge = dspy.ChainOfThought(OffscreenMoveSignature)

    def forward(self, world_now: str, move: str) -> dict[str, Any]:
        from monitor_data.schemas.llm_config import ModelRole

        from monitor_agents.dspy_runtime import dspy_context_for

        with dspy_context_for("canonkeeper", ModelRole.HEAVY):
            result = self.judge(world_now=world_now, move=move)
        impossible = str(result.impossible).strip().lower() in ("true", "yes", "1")
        return {"impossible": impossible, "reason": str(result.reason or "").strip()}


class EndedTieSignature(dspy.Signature):  # type: ignore[misc]
    """Which of these facts does this change make no longer true now?

    A fact that only tells what used to be (history, how it began, a past
    event) stays true. A fact that says how things stand now, and the change
    ends that, is no longer true: an alliance that broke, a thing now held by
    someone else, a place someone no longer runs. When unsure, keep the fact.
    """

    change = dspy.InputField(desc="What just changed in the world.")
    facts = dspy.InputField(desc="One fact per line, as '[id] statement'.")
    no_longer_true: list[str] = dspy.OutputField(desc="The ids of the facts the change makes untrue now; [] if none.")


class EndedTieModule(dspy.Module):  # type: ignore[misc]
    """Retires facts in free text that an ended relationship falsified (DL-14).

    Facts from a book or from play say a relationship in words, without the
    key that ties a fact to its edge, so only a reader can tell they ended.
    """

    def __init__(self) -> None:
        super().__init__()
        self.judge = dspy.ChainOfThought(EndedTieSignature)

    def forward(self, change: str, facts: str) -> list[str]:
        from monitor_data.schemas.llm_config import ModelRole

        from monitor_agents.dspy_runtime import dspy_context_for

        with dspy_context_for("canonkeeper", ModelRole.HEAVY):
            result = self.judge(change=change, facts=facts)
        return [str(i).strip().strip("[]") for i in (result.no_longer_true or [])]


class BatchContradictionSignature(dspy.Signature):  # type: ignore[misc]
    """Identify which candidate facts contradict the established canon context.

    Only flag a DIRECT logical contradiction with the context. Do not flag a
    fact merely for adding new, unrelated information.
    """

    context = dspy.InputField(desc="Established canon facts and axioms (the existing world).")
    new_facts = dspy.InputField(desc="A numbered list of candidate new facts, one per line, e.g. '1. ...\\n2. ...'.")
    language: str = dspy.InputField(desc=LANGUAGE_DESC)
    contradictions = dspy.OutputField(
        desc=(
            "For each candidate that DIRECTLY contradicts the context, output one line "
            "'INDEX: short reason' using the candidate's number. If none contradict, "
            "output exactly 'NONE'."
        )
    )


class BatchContradictionModule(dspy.Module):  # type: ignore[misc]
    """
    Detect contradictions for MANY candidate facts against a shared context in a
    single LLM call (chunked by the caller).

    This replaces N per-proposal ContradictionModule calls with one call per
    chunk, which is dramatically cheaper during bulk knowledge-pack ingestion.
    """

    _LINE_RE = re.compile(r"^\s*\(?(\d+)\)?\s*[:.\)\-]\s*(.+?)\s*$")

    def __init__(self) -> None:
        super().__init__()
        self.verify = dspy.ChainOfThought(BatchContradictionSignature)

    def forward(self, context: str, new_facts: str) -> dict[int, str]:
        """Return {index (1-based): explanation} for contradicting candidates."""
        from monitor_data.schemas.llm_config import ModelRole

        from monitor_agents.dspy_runtime import dspy_context_for

        with dspy_context_for("canonkeeper", ModelRole.HEAVY):
            result = self.verify(language=language_for(), context=context, new_facts=new_facts)

        raw = str(getattr(result, "contradictions", "") or "").strip()
        if not raw or raw.strip().upper() == "NONE":
            return {}

        flagged: dict[int, str] = {}
        for line in raw.splitlines():
            m = self._LINE_RE.match(line)
            if not m:
                continue
            idx = int(m.group(1))
            explanation = m.group(2).strip()
            if explanation.upper() != "NONE":
                flagged[idx] = explanation
        return flagged


class ImplicationContradictionSignature(dspy.Signature):  # type: ignore[misc]
    """Identify candidate facts that IMPLICITLY conflict with established canon.

    The direct check (``BatchContradictionSignature``) only fires on an outright
    contradiction: the candidate negates what the canon states outright. This
    check fires one level deeper — the candidate contradicts something the
    canon *implies*, so a chain of reasoning is needed to see the conflict.

    Flag-only. A finding here must never reject a proposal on its own (G-9).
    """

    context = dspy.InputField(desc="Established canon facts and axioms (the existing world).")
    new_facts = dspy.InputField(desc="A numbered list of candidate new facts, one per line, e.g. '1. ...\\n2. ...'.")
    language: str = dspy.InputField(desc=LANGUAGE_DESC)
    contradictions = dspy.OutputField(
        desc=(
            "For each candidate that IMPLICITLY contradicts the context — the conflict "
            "needs a chain of reasoning rather than an outright negation — output one "
            "line 'INDEX: short reason'. If none conflict, output exactly 'NONE'."
        )
    )
    implications = dspy.OutputField(
        desc=(
            "For each flagged candidate, output one line 'INDEX: the reasoning chain that "
            "makes it a conflict' (what the canon implies, and how the candidate denies "
            "it). Output 'NONE' when nothing is flagged."
        )
    )


class ImplicationContradictionModule(dspy.Module):  # type: ignore[misc]
    """
    Detect IMPLICATION-level contradictions for MANY candidate facts at once.

    Separate from the calibrated direct check: this module only fires when the
    conflict requires a reasoning chain (canon implies X, candidate asserts
    not-X). The result is advisory — the caller flags, it never rejects.
    """

    # Identical numbered-list output format as the direct batch check, so the
    # parsing is reused rather than duplicated.
    _LINE_RE = BatchContradictionModule._LINE_RE

    def __init__(self) -> None:
        super().__init__()
        self.verify = dspy.ChainOfThought(ImplicationContradictionSignature)

    def forward(self, context: str, new_facts: str) -> dict[int, dict[str, str]]:
        """Return {index (1-based): {"explanation": str, "implications": str}}."""
        from monitor_data.schemas.llm_config import ModelRole

        from monitor_agents.dspy_runtime import dspy_context_for

        with dspy_context_for("canonkeeper", ModelRole.HEAVY):
            result = self.verify(language=language_for(), context=context, new_facts=new_facts)

        raw = str(getattr(result, "contradictions", "") or "").strip()
        if not raw or raw.strip().upper() == "NONE":
            return {}

        flagged: dict[int, dict[str, str]] = {}
        for line in raw.splitlines():
            m = self._LINE_RE.match(line)
            if not m:
                continue
            idx = int(m.group(1))
            explanation = m.group(2).strip()
            if explanation.upper() != "NONE":
                flagged[idx] = {"explanation": explanation, "implications": ""}

        raw_implications = str(getattr(result, "implications", "") or "").strip()
        if raw_implications and raw_implications.strip().upper() != "NONE":
            for line in raw_implications.splitlines():
                m = self._LINE_RE.match(line)
                if not m:
                    continue
                idx = int(m.group(1))
                chain = m.group(2).strip()
                if chain.upper() == "NONE" or idx not in flagged:
                    continue
                flagged[idx]["implications"] = chain
        return flagged
