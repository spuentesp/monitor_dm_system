# Latency Optimization Plan

> **Status:** active (this document is the dedicated plan that was missing —
> see `docs/STATUS.md`, Latency section). **Target:** end-to-end play turn
> **< 40s at p95**, measured per turn and enforced by a warning log
> (`TURN_OVER_TARGET`). GM-assistant lookups have a separate bar of **≤ 30s
> per call** (the G11 table-test protocol budget).
>
> History: latency was an accepted, deferred concern. The scattered facts that
> used to live only in `docs/STATUS.md`, `GM_AS_AUTHORITY.md` ("Latency
> budget"), `GM_ASSISTANT_MODE_PLAN.md` and
> `docs/testing/gm_table_test_preflight_2026-11-11.md` are consolidated here.

## 1. Where the time goes (play turn)

Source: `GM_AS_AUTHORITY.md` "Latency budget", confirmed against the code.

| Stage | Live latency | Code |
|---|---|---|
| Context load | ~0.5–2s (embeds + DB reads) | `loops/scene_loop.py::load_context` |
| ReAct loop (`GMAgent.decide`, up to 5 serial tool-calling iterations) | 5–25s | `gm_agent.py::decide` |
| Combat shaping (when active) | variable | `loops/scene_loop.py::run_combat_node` |
| Narrator refinement (1 call no-roll; compat check + refine = 2 calls on rolled turns) | 5–15s | `narrator/agent.py::_reconcile_gm_draft` |
| Post-turn extraction (entities / memories / facts — already parallel graph edges) + checks | a few seconds | `scene_loop.py` nodes after `narrate` |
| MongoDB writes | 0.5–2s | `persist_turn_artifacts` et al. |
| **End-to-end turn** | **~15–60s observed** | `SceneLoop.run` |

The cost is **serial LLM calls**; nothing inside a turn is parallelized
across stages (the post-narrate extraction nodes are already parallel graph
edges). Pre-refactor median was ~14.8s; the GM-as-authority path is the same
order of magnitude with clearer error paths.

**Reconciling the 40s target with the 60s upper bound** (the inconsistency
flagged in `docs/STATUS.md`): the 15–60s range is *observed*, and the 60s end
is the worst case on a cold or slow provider, not a guarantee. The target
that STATUS.md states — **< 40s per turn** — is a p95 target over measured
turns, and since this plan it is *enforced*: every turn emits
`SCENE_TURN_MS` and a `TURN_OVER_TARGET` warning when it exceeds
`MONITOR_TURN_LATENCY_TARGET_S` (default 40). `GM_AS_AUTHORITY.md` now says
so explicitly.

## 2. What is already done

- **Live token streaming** (P-17, #144): NPC voice and the OpenAI-compatible
  session endpoint stream reply tokens — perceived latency, not total time.
  Measured by `scripts/measure_streaming_latency.py`.
- **Stream hardening (#153)**: a dead stream no longer leaves the chat stuck.
- **Per-call usage accounting (SYS-6)**: tokens/calls recorded and quota
  enforced mid-turn (`monitor_data/usage.py`). Measurement, not speed.
- **Per-node profiling (T-091)**: every scene-loop node logs
  `SCENE_SPAN <node>=<ms>ms` (`loops/scene_loop.py::_timed_node`).
- **Dynamic narrator routing**: routine turns go to STANDARD, high-intensity
  turns escalate to HEAVY (`dspy_runtime.py::resolve_dynamic_role`).
- **Lenient parsing + provider fallback** for structured-output failures
  (`lenient_parsing.py`, `BaseAgent.call_llm_structured`) — this fixed the
  Complication lookup 500, not its speed.

## 3. What this plan implements

| # | Change | Saves | Files | Status |
|---|---|---|---|---|
| L1 | Per-turn end-to-end instrumentation: `SCENE_TURN_MS` log line, `scene.turn_ms` histogram, `TURN_OVER_TARGET` warning past `MONITOR_TURN_LATENCY_TARGET_S` (default 40s), `turn_latency_ms` in the turn result | measurement, target enforcement | `loops/scene_loop.py` | done |
| L2 | Live measurement harness for end-to-end turn latency (p50/p95 vs target) | closes the "no recent end-to-end measurement" gap | `scripts/measure_turn_latency.py` | done |
| L3 | Parallelize the independent wrap-up steps (recap, canon tally, prep teaser, arc recap) with `asyncio.gather` | up to ~2 serial LLM calls → 1 critical path at session wrap-up | `ui/backend/.../routers/chat.py::wrap_up_session` | done |
| L4 | Improvise lookups: role override via `MONITOR_GM_IMPROVISE_ROLE` (default `light`; set `standard` to escape the slow `llama3.2:1b` LIGHT provider) + per-lookup latency log `GM_LOOKUP_LATENCY` with a warning past the 30s protocol bar | up to ~90s on the Name lookup when moved off the slow LIGHT provider | `gm_table.py::light_table_agent`, `routers/gm_tools.py` lookup endpoints | done |
| L5 | Opt-in narrator skip for simple no-roll Q&A turns (`oracle` / `rag_lookup` / `forced_narrative_clarification`): use the GM draft verbatim instead of one refine call, via `MONITOR_NARRATOR_SKIP_SIMPLE_TURNS=1` (default off pending playtest data) | one 5–15s LLM call on Q&A turns | `narrator/agent.py::_reconcile_gm_draft` | done (opt-in) |

## 4. Candidate optimizations — not scheduled (with reasons)

1. **Replace embed-plus-cosine route matching with a small classifier**
   (~10ms, noted in `GM_AS_AUTHORITY.md` "Latency at scale"). Deferred: the
   embedding route is also the semantic fallback; a classifier needs training
   data we don't have yet. Revisit after L1 has produced per-stage data.
2. **Merge the narrator compat check into the refine call** (rolled turns
   currently cost 2 serial LLM calls: `CompatCheckModule` + refine). Higher
   quality risk than L5 — the two-step path has dedicated tests
   (`test_narrator_refines.py`) and the compat label drives INCOMPATIBLE
   regeneration. Revisit with L1 data.
3. **Book decomposition wall-clock**: existing work targeted LLM call count
   (batch sizes, `scripts/estimate_book_calls.py`), not wall-clock. It is a
   background job, so it stays off the turn critical path; no action.
4. **Parallelize inside the ReAct loop**: tool calls in `GMAgent.decide` are
   inherently serial (each call depends on the previous observations). Not
   actionable without changing the reasoning protocol.

## 5. Measuring

- **Per turn (live)**: `scripts/measure_turn_latency.py` drives a session over
  HTTP, timestamps each turn, and reports p50/p95 against the
  `MONITOR_TURN_LATENCY_TARGET_S` target. Run it before/after any change
  from section 3.
- **Per stage (always on)**: `SCENE_SPAN <node>=<ms>ms` log lines and the
  in-process `scene.turn_ms` histogram (`monitor_agents/utils/metrics.py`).
- **GM lookups**: `scripts/gm_table_test_preflight.py` already records
  per-call seconds for every `/gm/*` endpoint the G11 protocol touches;
  `GM_LOOKUP_LATENCY` adds the same line to production logs.

## 6. Open data gaps (as of this plan)

- No recent end-to-end turn-latency distribution — L1/L2 close this; the
  15–60s budget above is undated (play passes last run 2026-07-23).
- The G11 human table test (≥2h session measuring `/gm/*` per call) has not
  been run since the preflight; L4's logging makes the next run
  self-measuring.
