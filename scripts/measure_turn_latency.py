#!/usr/bin/env python3
"""Measure end-to-end play-turn latency against a live backend.

Drives the real turn endpoint — ``POST /api/chat/{session_id}/send`` — exactly
as the Conversatory does, and timestamps each full turn (request sent to GM
reply returned). This is the wall-clock number behind the
``< 40s per turn`` target in docs/STATUS.md and the per-stage ``SCENE_SPAN``
lines in the backend log; see docs/architecture/LATENCY_OPTIMIZATION_PLAN.md.

Per turn it records the total seconds; the summary reports min / median /
p50 / p95 / max and whether the p95 is under the target
(``--target-s``, default ``MONITOR_TURN_LATENCY_TARGET_S`` or 40).

This script needs a live backend with a configured model and an existing
session in active play; the coordinator runs it (it is not part of the
hermetic suite). It never prints or stores the API token. Usage:

    MONITOR_API_TOKEN=... uv run python scripts/measure_turn_latency.py \
        --session-id <id> --turns 5

    MONITOR_API_TOKEN=... uv run python scripts/measure_turn_latency.py \
        --session-id <id> --turns 5 --message "I look around." --message "I ask the barkeep about the cult."

Exit code 0 when the p95 is within the target, 1 otherwise — so it can gate
a release or a table test. Without a backend it fails fast with a connection
error — it is a measurement tool, not a test.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://localhost:8000"
DEFAULT_TURNS = 5
DEFAULT_TARGET_S = 40.0
DEFAULT_MESSAGES = [
    "I look around the room.",
    "I ask what people here are whispering about.",
    "I move toward the door and listen at it.",
    "I greet the nearest person and introduce myself.",
    "I search the shelves for anything useful.",
]


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------


def quantile(sorted_values: list[float], q: float) -> float | None:
    """Linear-interpolated quantile of an ascending-sorted list, or None if empty."""
    if not sorted_values:
        return None
    if not 0.0 <= q <= 1.0:
        raise ValueError("q must be in [0, 1]")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * frac


def summarize(turn_seconds: list[float], target_s: float) -> dict[str, Any]:
    """Aggregate per-turn seconds into a compact summary with a pass/fail."""
    ordered = sorted(turn_seconds)
    p95 = quantile(ordered, 0.95)
    return {
        "turns": len(turn_seconds),
        "target_s": target_s,
        "min_s": ordered[0] if ordered else None,
        "median_s": statistics.median(ordered) if ordered else None,
        "p95_s": p95,
        "max_s": ordered[-1] if ordered else None,
        "p95_within_target": (p95 is not None and p95 <= target_s),
    }


# ---------------------------------------------------------------------------
# HTTP (stdlib only — no extra deps for a coordinator-run script)
# ---------------------------------------------------------------------------


def send_turn(
    base_url: str, token: str, session_id: str, message: str, timeout: float
) -> dict[str, Any]:
    """One full play turn via POST /api/chat/{session_id}/send; returns its timing."""
    req = urllib.request.Request(  # noqa: S310
        base_url.rstrip("/") + f"/api/chat/{session_id}/send",
        data=json.dumps({"content": message, "chat_mode": "ic"}).encode("utf-8"),
        method="POST",
    )
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    run: dict[str, Any] = {"message": message, "seconds": None, "status": None, "error": None}
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            resp.read()
            run["status"] = resp.status
    except urllib.error.HTTPError as exc:
        run["status"] = exc.code
        run["error"] = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}"
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        run["error"] = f"{type(exc).__name__}: {exc}"
    run["seconds"] = time.monotonic() - started
    return run


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default=os.environ.get("MONITOR_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--session-id", required=True, help="Existing chat session in active play")
    parser.add_argument("--turns", type=int, default=DEFAULT_TURNS, help="Number of turns to send")
    parser.add_argument(
        "--message",
        action="append",
        dest="messages",
        default=None,
        help="Turn text; repeatable. Cycles through DEFAULT_MESSAGES when omitted.",
    )
    parser.add_argument(
        "--target-s",
        type=float,
        default=float(os.environ.get("MONITOR_TURN_LATENCY_TARGET_S", DEFAULT_TARGET_S)),
        help="Per-turn p95 target in seconds (default: MONITOR_TURN_LATENCY_TARGET_S or 40)",
    )
    parser.add_argument(
        "--timeout", type=float, default=180.0, help="Per-turn HTTP timeout in seconds"
    )
    parser.add_argument(
        "--json-out", default=None, help="Optional path to write the raw measurements as JSON"
    )
    args = parser.parse_args(argv)

    token = os.environ.get("MONITOR_API_TOKEN", "")
    messages = args.messages or DEFAULT_MESSAGES

    runs: list[dict[str, Any]] = []
    for i in range(max(1, args.turns)):
        run = send_turn(
            args.base_url, token, args.session_id, messages[i % len(messages)], args.timeout
        )
        runs.append(run)
        label = f"{run['seconds']:.1f}s" if run["seconds"] is not None else "n/a"
        print(
            f"[turn {i + 1}/{args.turns}] {label} status={run['status']} {run['error'] or ''}".rstrip()
        )
        if run["error"] and run["status"] is None:
            print(
                "connection failed — is the backend running and is the token valid?",
                file=sys.stderr,
            )
            return 2

    turn_seconds = [r["seconds"] for r in runs if r["seconds"] is not None and r["status"] == 200]
    summary = summarize([s for s in turn_seconds], args.target_s)
    print(json.dumps(summary, indent=2))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"summary": summary, "runs": runs}, fh, indent=2)
    if not turn_seconds:
        print("no successful turns measured", file=sys.stderr)
        return 2
    return 0 if summary["p95_within_target"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
