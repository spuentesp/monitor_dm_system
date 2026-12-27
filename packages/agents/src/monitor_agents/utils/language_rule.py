"""The language a reply to the player is written in (P-8).

LAYER: 2 (agents)

Models that write in several languages slip words of another one into a
reply (a Chinese word in Spanish prose, an English verb mid-sentence). The
rule is stated to the model where the reply is written; nothing filters
words afterwards (de-heuristic principle).
"""

from __future__ import annotations

LANGUAGE_RULE = (
    "Write every word in the language the player writes in; before the player has written, "
    "in the language of the story premise and the world's own texts. Never mix in a word, "
    "phrase or script of another language; names of people and places stay as they are."
)

# For what the world itself records (off-screen moves, play facts, the ledger):
# no player line to follow, so the scene's and the world's language.
WORLD_LANGUAGE_RULE = (
    "Write it in the language the scene and the world's own texts are written in. Never mix in a "
    "word, phrase or script of another language; names of people and places stay as they are."
)

__all__ = ["LANGUAGE_RULE", "WORLD_LANGUAGE_RULE"]
