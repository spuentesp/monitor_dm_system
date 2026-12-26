"""The recap a player reads when a scene ends (P-8, M-36).

LAYER: 2 (agents)

It used to be asked of the opening writer with no scene in its context, which
wrote a new scene, in English, instead of summing up the one that ended.
"""

from __future__ import annotations

import dspy
from monitor_data.schemas.llm_config import ModelRole

from monitor_agents.dspy_runtime import dspy_context_for
from monitor_agents.utils.language_rule import LANGUAGE_RULE


class SceneRecapSignature(dspy.Signature):  # type: ignore[misc]
    """Sum up the scene that just ended for the player who played it.

    Tell what happened and how it left things, from these turns only: invent
    nothing. Third person, past tense, no game mechanics.
    """

    turns: str = dspy.InputField(desc="The scene's turns, oldest first, as 'PLAYER: ...' and 'GM: ...'.")
    recap: str = dspy.OutputField(desc=f"Two or three sentences. {LANGUAGE_RULE}")


class SceneRecapModule(dspy.Module):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__()
        # Predict left MiniMax without its field markers on long scenes, and the recap was lost.
        self.write = dspy.ChainOfThought(SceneRecapSignature)

    def forward(self, turns: str) -> str:
        with dspy_context_for("narrator", ModelRole.LIGHT):
            return str(self.write(turns=turns).recap or "").strip()


__all__ = ["SceneRecapModule", "SceneRecapSignature"]
