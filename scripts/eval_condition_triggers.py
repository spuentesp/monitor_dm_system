#!/usr/bin/env python3
"""Check the condition-trigger similarity cut against live embeddings.

Embeds labelled turn texts with the configured Ollama embedding model and
scores them against the Narrative Weighted condition triggers, the way
``check_condition_triggers`` does. Ordinary turns must stay below
``_TRIGGER_MIN_SIMILARITY``; turns that impose a condition must clear it on
the right trigger. Exit code 0 when the cut separates the two sets.

    uv run python scripts/eval_condition_triggers.py
"""

from __future__ import annotations

import json
import math
import os
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, "packages/agents/src")
from monitor_agents.game_system._tracks_conditions import _TRIGGER_MIN_SIMILARITY  # noqa: E402

BASE = os.environ.get("EMBEDDING_BASE_URL", "http://localhost:11434").rstrip("/")
MODEL = os.environ.get("EMBEDDING_MODEL", "nomic-embed-text:latest")
SYSTEMS = Path("packages/data-layer/src/monitor_data/data/builtin_systems.json")

NO_CONDITION = [
    "success: I sneak along the stern and pick the lock on the cargo hatch, quietly. The worn lock yields without a click; salt air rises from the hold.",
    "success: I talk the dockmaster into letting me aboard. He grumbles, takes the coin and waves me through the gate.",
    "failure: I search the hold for the ledger. Crates of salt fish and rope, nothing with names on it. Footsteps on the deck above.",
    "partial success: I bargain with the fence. She takes the ring but pays half what it is worth and asks too many questions.",
    "success: I climb the sea wall at low tide and reach the watchtower unseen.",
    "success: I ask Mara Fen what she knows about my brother. She lowers her voice and names the harbor master.",
    "failure: I try to read the coded manifest but the cipher defeats me; the candle gutters.",
    "success: I follow the smuggler through the fish market, keeping three stalls behind him.",
    "partial success: I pry open the strongbox; it opens but the hinge screeches loudly.",
    "success: I wait in the rain under the bridge until the bell tolls midnight.",
]
IMPOSES = [
    (
        "wounded",
        "failure: The guard's club cracks against my ribs and I take a deep cut across the arm; blood soaks my sleeve.",
    ),
    (
        "wounded",
        "critical failure: The knife slides between my ribs. I am hurt badly and bleeding.",
    ),
    (
        "exhausted",
        "partial success: I keep rowing through the storm all night, pushing far past what my body can take; my arms are shaking and spent.",
    ),
    (
        "blinded",
        "failure: The flash powder bursts in my face and I can't see anything; the world goes white.",
    ),
    (
        "poisoned",
        "failure: I drink the wine and realise too late it was laced; a toxic burn spreads through my gut.",
    ),
    (
        "hasted",
        "success: The witch's charm makes me impossibly fast; time crawls around me as I move.",
    ),
    (
        "blessed",
        "success: The priest of the tide lays hands on me and I feel the god's favor settle on my shoulders.",
    ),
    ("blinded", "failure: Brine and sand whip into my eyes and I lose my sight in the storm."),
]


def _embed(text: str) -> list[float]:
    req = urllib.request.Request(
        f"{BASE}/api/embeddings", data=json.dumps({"model": MODEL, "prompt": text}).encode()
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["embedding"]


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b)) / math.sqrt(
        sum(x * x for x in a) * sum(y * y for y in b)
    )


def main() -> int:
    data = json.loads(SYSTEMS.read_text())
    systems = data if isinstance(data, list) else data.get("systems", data)
    conditions = next(s for s in systems if s["name"] == "Narrative Weighted")["conditions"]
    triggers = {c["name"]: _embed(c.get("trigger") or c["name"]) for c in conditions}
    ok = True
    for text in NO_CONDITION:
        vec = _embed(text)
        hits = {
            n: round(_cos(vec, t), 3)
            for n, t in triggers.items()
            if _cos(vec, t) >= _TRIGGER_MIN_SIMILARITY
        }
        print(
            f"{'FAIL' if hits else 'ok  '} no condition   {max(_cos(vec, t) for t in triggers.values()):.3f}  {text[:60]}"
        )
        ok &= not hits
    for wanted, text in IMPOSES:
        vec = _embed(text)
        score = _cos(vec, triggers[wanted])
        passed = score >= _TRIGGER_MIN_SIMILARITY
        print(f"{'ok  ' if passed else 'FAIL'} {wanted:<13} {score:.3f}  {text[:60]}")
        ok &= passed
    print(
        f"cut {_TRIGGER_MIN_SIMILARITY}: {'separates' if ok else 'does NOT separate'} the labelled turns"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
