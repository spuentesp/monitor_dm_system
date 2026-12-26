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

__all__ = ["LANGUAGE_RULE"]
