---
description: "Canonical project status: what is shipped, what is not, quality gates. Verified against code."
tags: [status, canonical, verified]
layer: 0
---

# MONITOR — Project Status

> **Quality gates re-run 2026-11-30** at `72438e1` (after PR #160). Feature sections were
> **verified 2026-11-09** against code at `216101c` (PR #138 merged); older entries keep
> their inline verification dates (e.g. 2026-07-23). Verified by direct code inspection
> (not inferred from docs or diffs).
> This is the canonical status doc referenced by `CHANGELOG.md` and `conductor/plan.md`.
> When a claim here conflicts with another doc, this doc wins — and please fix the other doc.

## Quality gates

| Gate | State |
|------|-------|
| Unit/integration suite | 10,859 passed, 236 skipped (2026-11-30), hermetic (no keys/network, never reads a local `.env`), ~5 min with `-n auto` — `uv run pytest packages tests -q -n auto` |
| E2E (full stack) | 147 tests incl. three mode walkthroughs — `RUN_E2E=1 RUN_INTEGRATION=1 uv run pytest tests/e2e -q --timeout=300` |
| Lint / format | `uv run ruff check packages scripts` (incl. BLE001/S110/S112/E722) / `uv run ruff format packages` |
| Types | `uv run mypy packages/data-layer/src packages/agents/src packages/cli/src packages/ui/backend/src --cache-dir /tmp/mypy-cache` (strict) |
| Layer boundaries | `python scripts/check_layer_dependencies.py` |
| Mutation testing | **Local only, not in CI** (workflows removed 2026-11-03 as too costly) — `make test-mutation` / `scripts/mutation_diff.py --base <ref>`; allowlist in `scripts/mutation_allowlist.toml`. No mutation score is claimed (T-017 stands). |
| Sealed suites | `tests/verification/**` and `tests/property/**` guarded by `scripts/sealed_suite_guard.py` + CODEOWNERS; changes need the maintainer `sealed-override` label |
| Live LLM-vs-LLM playtests | `scripts/live_llm_gm_vs_player_test.py`; transcripts are written to `docs/testing/live_gm_vs_player/`, which is **gitignored** (local only, not in the repo) |
| Live tenancy smoke | `scripts/live_tenancy_smoke.py` — two-user adversarial pass in the weekly integration workflow (42/42 on first green run) |

## Live smoke

Last verified play pass through the UI: T-055 (2026-06-13, dockerized stack, full core
loop via UI). **This predates auth/tenancy (PR #138), the UX release (PR #157/#158:
PlayConsole split, rewind, quick start) and the latency work (PR #160) — the Auto-GM loop
has not had a live UI pass on current code.**
Live multi-world verification 2026-07-23: three 9-turn LLM-GM-vs-LLM-player sessions
(Fallout 2d20, VtM V20, Death in Space) against the real chat API — 0 errors; transcripts
were written locally to the gitignored `docs/testing/live_gm_vs_player/` and are not in
the repo. Server-authoritative tap-to-roll and auto-roll-and-weave live-verified the same
day.

**GM Assistant (Co-Pilot) verified 2026-11-06** — API-level pass against the
live stack (backend + Mongo/Neo4j/Qdrant + a live chat provider), 11/11 steps:
create a `gm_assistant` recording → log an entry → per-entry insights
(participants `["Mira"]`, location `the sunken chapel`, one candidate fact) →
live contradiction check (no alert — this universe carries no contradicting
canon) → wrap-up digest → persisted recap (`persisted: true`) → archive flag
round-trip → archived flag visible in `GET /api/chat` → server dice `2d6+3` →
scratchpad note persisted → universe bound system resolved. Browser rendering
of the recorder UI (Active/Archived optgroups, Archive button, scratchpad
ingest hint) is covered by vitest, not by this pass. Transcript:
`docs/testing/live_gm_assistant_phase_a_2026-11-06.md`.

## Book decomposition (I-17, 2026-11-04)

The PDF reader now uses a lossless book tree, for all uploads. On Dune, sections went from 5× the book's text to about 1×, and chunks from 3,730 to 889. The Analyzer's sample is now repeatable and spans the book. Decomposition itself is off by default: `MONITOR_BOOK_DECOMPOSITION=1` runs it as a resumable background job. `MONITOR_BOOK_COVERAGE`, `MONITOR_BOOK_GRAPH` and `MONITOR_BOOK_NEO4J` add optional steps. Storage has run on real MongoDB and Neo4j, and one Dune chapter has run with live models, with 27 of 30 sampled claims labeled canon as written. Claims review sends to a person can be accepted, edited or rejected from the job's "Review claims" panel, and accepted ones join the book's pack. Documents indexed before this change keep their old chunks until deleted and uploaded again. See [the implementation plan](architecture/BOOK_DECOMPOSITION_IMPLEMENTATION_PLAN.md).

## Hardening (2026-10-16/17)

Anti-reward-hacking program (spec: `docs/superpowers/specs/2026-10-16-anti-reward-hacking-design.md`):
sealed T_test suites, diff-scoped mutation gate (process-group kill on timeout,
line-anchored allowlist), DST suite with tool/node invocation-topology counters,
~500 blind-`except` sites annotated or narrowed, and six pre-existing failures fixed
(raw-UUID MCP args, invalid `fact_type`, CanonKeeper write-tool parity, test doubles).
2026-11-02: strict mypy back to zero errors; CI lint scope now `packages scripts`.

## Auth & multi-tenancy (PR #138, 2026-11-09)

Merged as `216101c` (PR #138): accounts, sessions, Google OAuth, admin console and
per-owner API authorization, plus the follow-up hardening (fail-closed principal
resolution, body-ID ownership checks, CSRF on auth posts including login/signup,
rate limits, password change, session control). Verified against code:

- **Identity (Postgres)** — users, auth_sessions, api_tokens, oauth_accounts, bans,
  email verification, per-user prefs; `multiverses.owner_id` / `worlds.owner_id`
  ownership registry; checksummed migration runner
  (`packages/data-layer/src/monitor_data/db/postgres.py:620`). Argon2id hashing in
  `packages/data-layer/src/monitor_data/security.py`.
- **Request security** — session cookie + bearer API tokens (`monitor_ui/auth.py`),
  double-submit CSRF + origin check covering login/signup
  (`monitor_ui/main.py:271`), rate-limited signup/login, security headers.
  `MONITOR_AUTH_DISABLED=true` is the explicit local-development mode.
- **Ownership enforced at the backend** — routers enforce ownership via the
  router-level `resource_route_guard` dependency or explicit `require_*_owner`
  calls (shared resolvers in `monitor_ui/ownership.py`): owner predicates in the
  storage query before pagination, foreign/missing private IDs return the uniform
  404, rootless Mongo docs carry `owner_id`, Neo4j/Qdrant inherit via `universe_id`.
  The chat WebSocket authenticates and checks ownership before `accept()`
  (`routers/chat.py:1337`, closes 4401/4404).
- **Routes/UI** — `/api/auth` (signup/login/logout/me/password/tokens/Google OAuth),
  `/api/admin` (user list, ban/unban, role, self-guards), frontend `/login` and
  `/admin` pages.

Re-verified against the code 2026-11-11: three of the four items this paragraph
listed as open are **done**, and the fourth was a real gap — now closed.

- **Provider API keys are encrypted at rest** — `encrypt_provider_api_key` /
  `provider_key_encryption_enabled` (`db/postgres.py`), Fernet-keyed. The key
  comes from `MONITOR_PROVIDER_KEY_ENCRYPTION_KEY`; **unset, the key is stored
  in plaintext** and the data layer warns once. Setting the env var is an
  operator action, not a code change.
- **Per-user LLM spend quota exists** — `monitor_data/usage.py` records tokens
  and calls *per model call* for the acting owner and refuses the next call
  once the owner is over their daily cap; the caps are per-user overrides
  (`user_usage_limits`), settable from the admin console
  (`PUT /admin/usage/{user_id}/limits`) and exposed as `GET /admin/usage`.
  The HTTP `usage_quota_guard` is the pre-request face of the same check.
- **The hidden Conversatory universe is per-owner** —
  `ensure_conversatory_universe(owner_id)` looks the world up in the
  ownership registry (`worlds.kind = 'conversatory'`), never by name. (The
  shared sentinel *player* entity is deliberate: it keys NPCVoice's
  relationship tracking across a character's conversations.)
- **The pre-auth owner backfill is now a tool** — `POST
  /admin/ownership/backfill` (`PostgresClient.ownership_backfill`) claims the
  rows that still carry no `owner_id` for one owner, idempotently: a second
  run claims nothing, and rows that already have an owner are never
  touched.

## UX, accounts & back-office release (PR #157/#158, 2026-11-25)

Target: a handful of invited users. Plan and per-phase status:
[`UX_TENANCY_BACKOFFICE_PLAN.md`](architecture/UX_TENANCY_BACKOFFICE_PLAN.md). UX-0…UX-7
are implemented: invite-only signup (`MONITOR_SIGNUP_MODE`), password reset by email
(verified in CI against a local SMTP sink), first-admin bootstrap
(`scripts/create_admin.py`), admin Users/Invites/Usage/Providers tabs, every
user-scoped write tool owner-checked at the tool boundary (exceptions listed in
`MULTI_TENANCY_PLAN.md` §4), GM Assistant page split, PlayConsole split with
reconnect/cancel and rewind-based undo/edit/regenerate, ESLint gated in CI.

Operator steps still required for a deployment (not code): SMTP credentials for the
reset email, and `MONITOR_PROVIDER_KEY_ENCRYPTION_KEY` (unset → provider keys stored in
plaintext). Known edge: a rewind landing on the start of a conversation does not reset the
session's `conversation_active` fields.

## Marketplace (MP-10, MP-11, 2026-12-01)

Users publish worlds, standalone characters and character templates as frozen,
sanitized listings; other signed-in users browse `/marketplace` and import their
own copy. World imports become a new world committed by CanonKeeper. Content
backed by ingested documents needs the publisher's attestation. Plan and status:
[`MARKETPLACE_PLAN.md`](architecture/MARKETPLACE_PLAN.md). The old
`/api/ingest/packs/public` gallery was retired.

Live-verified 2026-12-01 against a local Docker stack with auth enabled (not yet
on Fly):

- `scripts/live_tenancy_smoke.py`, all stages: 55/55 checks pass, including the
  14 marketplace checks (character publish, import, unlist, relist, admin remove).
- A world round trip on real Neo4j: user A built a world (two same-named
  instances of one archetype, relationships, canon- and proposed-level facts and
  axioms), published it, and user B imported it. The copy matched the source
  graph exactly. A retconned entity, a player-knowledge fact and a scene-backed
  fact existed in the source and were left out. The listing contained no
  internal ids.
- Browser: login and "Import a copy" through the production Next.js build
  (201, no 403), which confirms the CSRF header fix.

Also fixed the same day: the frontend sent the CSRF header only on a few auth
calls, so every other browser write would have been refused (403) on an
auth-enabled deploy (`ded9d0d`).

## Usability test and tenancy audit (2026-12-01)

Two users (a builder and an importer) used the app in a real browser on a local
auth-on stack, deciding each step from the screen. It found, and this branch
fixes:

- **Cross-tenant leaks.** The Entities tab listed other users' entities and
  opened their private profiles; `POST /entities/entities` and `/batch` created
  entities in another user's universe (the router guard read only path and
  query ids, and the entity tools never asserted ownership); the portrait and
  scene routes, `/entities/generate`, `/ingest/packs/merge` and
  `/ingest/proposals/batch` took another user's character, conversation, pack
  or proposal; `/ingest/kgs` listed every user's packs; the Explorer rooted the
  graph at the first universe in the database. `resource_route_guard` now also
  checks ids in a JSON body, the entity tools assert ownership when an owner is
  bound, and `tests/test_no_ignored_model_kwargs.py` fails on any data-layer
  model built with a keyword that is not a field (pydantic ignores it silently).
  The live smoke now creates a world entity and probes these routes (56/56).
- **Blockers.** A blank world needed a description the forms call optional
  (silent 503/404); batch delete returned 500 for everyone.
- **Honesty.** Non-admins saw a red "Offline" and "Health unreachable".
  Internal labels (Q-11, P-18) removed from user screens.

Decisions and known limits:

- `/change-log` (the History page) is **operator-only**. Entries carry no owner
  or universe, so a per-user view cannot be filtered before pagination. Per-user
  history needs a `universe_id` on entries and a backfill.
- Game systems are private to their owner, admins included. An admin can publish
  their own to a pool every user reads; any admin can withdraw one. Owners edit
  and delete theirs; writing one by hand is still admin-only (2026-12-13).
- `/modes/active` keeps one process-wide value: one user's change applies to
  everyone.
- The world, universe and ego graphs fetch up to 1000 relationships across all
  universes and filter afterwards; past 1000 relationships in a shared database
  a user's edges would drop. Ownership should filter before the limit.
- Not covered: play (needs an AI provider), and imported worlds do not yet show
  where they came from.

## GM Assistant wave (2026-11-11)

Four of the six remaining GM-assistant gaps shipped on
`gap/wave1-integration`, plus the behaviour tests that were the stated first
priority. Everything below is code-level done; the human table test (G11)
has still not been run, so none of it is field-validated.

- **Behaviour tests for the basic workings** — a hermetic stack
  (`tests/behavior/_hermetic_stack.py`) that runs the *real* MCP tool path
  over a mongomock Mongo and a quiet graph, so a behaviour test exercises
  the shipped code rather than a pile of doubles. Covers the shipped GM
  surfaces (share CF-14, combat CF-9, world clock CF-11, arc recap CF-12,
  recorder corrections G03, canon queue CF-8) and the autonomous play
  loop's resolve/persist/scene-end nodes.
- **G08 — contradiction hardening.** A labelled, per-class recall corpus
  (`canonkeeper/recall_corpus.py`: 26 violating probes over four classes,
  20 known-good probes) and a repeatable harness
  (`scripts/eval_canonkeeper_recall.py`) that reports recall *per class* —
  the 2026-11-07 measurement was one percentage over eight cases. Measured
  against `mimo-v2.6-flash`: **per-candidate checking reaches 100% on
  direct negations, status antonyms and timeline violations, 83% on
  reasoning chains, with a 5.0% false-positive rate** — every class at or
  above its floor, where the batched shape missed a direct negation and
  three chains. The shipped defaults follow the measurement
  (`CANONKEEPER_PER_CANDIDATE_CHECKS=true`,
  `CANONKEEPER_FOCUSED_CONTEXT=false`; the focused-context builder stays
  available but costs one status-antonym case). Record:
  `docs/testing/canonkeeper_recall_measurement_2026-11-11.md`. The CF-8
  accept path now refuses a contradiction silently: a proposal carrying a
  direct-contradiction flag needs an explicit `override_reason`, the
  override is written to a Mongo audit trail
  (`canon_override_audit`), and an owner in hard-rejection mode
  (`CANONKEEPER_HARD_REJECTION_DEFAULT`, off, per-owner via
  `user_preferences_by_user`) gets a flat 409 instead.
- **G06 — encounter difficulty (CF-13).** Deterministic arithmetic
  (`game_system/difficulty.py`): the bound game system's own difficulty
  rules when it has any, the generic convention otherwise, and `unrated`
  rather than a guess when there is nothing to compare. `POST
  /gm/encounter/check` answers "is this fight fair?" and shows its
  working; the CF-7 session prep carries the estimate for a combat hook,
  with a badge that shows the arithmetic next to the label.
- **G09 — knowledge inspector (CF-15).** `GET /gm/knowledge/{entity_id}`
  lists every fact, memory and pending proposal the system attributes to a
  character, each with its provenance, with the doubtful attributions
  marked by an explicit heuristic. `POST
  /gm/knowledge/{entity_id}/challenge` stages the GM's objection as a CF-8
  proposal — it never writes canon. The lookups panel gained a Knowledge
  tab that shows the audit and stages the challenge.
- **G02 — audio capture (CF-10), backend first.** A pluggable
  transcription registry (`llm/transcription_providers.py`): a hosted
  OpenAI-compatible endpoint (any provider row with
  `role='transcription'` — OpenAI, Groq, Azure, or a self-hosted gateway
  fronting the workspace's own models) or a local whisper install
  (`MONITOR_TRANSCRIPTION_COMMAND`), chosen by configuration rather than
  code. `POST /gm/audio/transcribe` stores the recording under an
  owner-scoped key and transcribes it; `POST
  /gm/audio/transcripts/{id}/queue` turns a reviewed segment into the same
  capture proposals a typed entry produces, and the recorder panel gained
  the upload-and-review surface. **Not shipped:** the live pass (phase 5).

### GM Assistant follow-up (2026-11-12/13)

Post-#147 review fixes plus the remaining phase-4 panels, on
`gap/wave1-integration` (merged as PR #154, `b80ed01`):

- **Knowledge corrections are now end-to-end.** The inspector's Challenge
  flow stages a CF-8 proposal that can retract an attribution
  (`knowledge_excluded` honored by `fact_visible_to`, the audit, and the
  proposal queue) or correct the statement; accepting it applies the
  change through CanonKeeper across MongoDB + Qdrant + fact properties.
  The multi-store write is checkpointed (`knowledge_retraction_checkpoint`)
  and retryable, and an **auto-reconciler**
  (`monitor_ui/correction_reconcile.py`, swept every
  `MONITOR_CORRECTION_RECONCILER_INTERVAL` seconds) now completes
  interrupted accepts on its own — no manual retry needed. Edit/defer/reject
  stay blocked mid-flight; a correction whose target moved under it is
  marked `knowledge_reconciliation_error` for a human instead of being
  retried. Staged challenges detect a stale attribution ("review it again")
  instead of applying over changed text.
- **G02 phase 4 — segment review UI.** `AudioTranscriptPanel` (now inside
  `SessionRecorder`, session/story/scene-scoped): play the segment, edit
  the text, map the speaker, queue as an entry. Upload keys are
  collision-proof (`uuid4` prefix); failed transcriptions delete the
  stored recording.
- **G09 phase 4 — inspector panel.** `KnowledgePanel` with paginated
  provenance (`offset`/`next_offset` through tool, agent, route, and UI),
  a story selector, and retract/correct challenge dialogs.
- **Review-panel fixes.** Batch verdict paths (by ids and by filter) route
  through `accept_proposal`, so a batch accept cannot sidestep the G08
  override requirement; the by-filter path owner-checks each match;
  `_resolve_review_flags` merges flags instead of dropping them.

Follow-ups landed 2026-11-13:

- **P3.2(b) — story attribution from scratchpad ingest.** Notes ingested
  during a recorded session now stamp the recording's `story_id` onto the
  ingestion job and every proposal the pack materialises (explicit on the
  apply request, inherited from the job otherwise), so story-scoped review
  sees them alongside the ingest job's listing.
- **Provider-key encryption is enabled on the dev worktree** — a Fernet key
  was generated into `.env` (`MONITOR_PROVIDER_KEY_ENCRYPTION_KEY`) and the
  variable documented in `env.example`. Re-save existing provider keys with
  the stack up to encrypt rows written before the key existed.

## Shipped (verified 2026-07-23)

- **Core play loop** — GMAgent → Narrator → Resolver pipeline, web chat + CLI.
- **Dice experience (P&F §2)** — server-authoritative rolls, one-beat structured roll
  action, auto-roll-and-weave on pending rolls, per-session roll model, dice only on
  `propose_roll`/`contested`.
- **Suggested-action chips (P&F §3)** — `packages/agents/src/monitor_agents/narrator/narrator.py:161` →
  `scene_loop.py:181,432` → `PlayConsole.tsx:347-356`.
- **Forge/Play UI split (P&F §4)** — `/forge` (hub, apply, editor, review) vs `/play`;
  ProposedChange review UI accepts/rejects/commits to canon.
- **Resume-aware openings (P&F §5, partial)** — `chat_opening.py:136-156` via RecapAgent;
  tested (`packages/ui/backend/tests/test_build_gm_opening_resume.py`).
- **GM conditioning** — CAMPAIGN_INTENT pre-question when no story_premise
  (`session_zero_loop.py:47-52`, `chat_loops.py:985`); StoryLoop→SceneLoop `story_state`
  threading (wired 2026-07-23).
- **Persona→Session-Zero bridge** — returning personas shrink the interview to as few as
  2 questions (`session_zero_loop.py:333-343`, `chat_loops.py:966-981`).
- **Freeform default in web UI (P&F §1, partial)** — narrative mode default + visible
  "Play style" selector (`SetupPanel.tsx:67-68,238-243`).
- **Character-creation parsing** — LLM structured extraction replacing regex
  (`character_creation_loop.py:692-872`); attribute/skill step isolation fixed (:244-246).
- **Ingestion hardening** — degenerate-extraction detection with `needs_review` +
  `degenerate_reason` (`_game_system_persistence.py:582-616`); PARTIAL job status with
  failed batch/section detail (`ingestion_pipeline.py:598-667`); provenance
  (`source_ref`/`evidence_refs_json`) on extracted items; `step_type` content
  cross-check (:343-397); multi-column PDF reading order (`pdf_processing.py:290-343`);
  upload-time SHA-256 duplicate rejection; 200MB size cap + 64MB mmap streaming budget.
- **CanonKeeper LLM contradiction detection** — DSPy ChainOfThought per-fact and batch
  (`canonkeeper.py:345-360,629-643`, `packages/agents/src/monitor_agents/canonkeeper/verification.py`); keyword heuristic is
  fallback only.
- **Pack operations UI** — batch select + Merge/Export/Clone/Slice, all wired
  (`PackLibrary.tsx` ↔ `pack_library.py`).
- **Universe forking** — end-to-end: `POST /universes/{id}/fork` + Fork button on the
  snapshots page.
- **GM Assistant web surface** — `/gm` page: session recorder, plot hooks, session prep,
  handouts (`gm_tools.py:103-155`).
- **Downtime & progression (P-21)** — downtime trigger in scene_loop, level-up
  endpoints, `progression_loop.py`.
- **Narrator hallucination guard ([G-4], 2026-07-23)** — empty-sheet sentinel
  prepended by `Narrator._build_actor_block` when stats / inventory /
  conditions / personality / state_tags are all empty; prompt-level
  do-not-invent rule added to `setting_anchor` in
  `packages/agents/src/monitor_agents/narrator/narrator.py`. Stops the live-recorded bug where the narrator
  invented a clan the player never picked. Test:
  `packages/agents/tests/test_narrator_hallucination_guard.py`.
- **Session Zero skip-preplay affordance ([G-1 (c)], 2026-07-23)** —
  `POST /api/chat/{session_id}/skip-preplay` — 404 unknown session, 409
  if `phase` not in {awaiting_character, session_zero, char_creation}.
  Pops both loop caches (`pop_session_zero_loop`, `pop_character_creation_loop`),
  flips `phase` to `active_play`, generates a prologue via
  `_generate_prologue` (with a generic-opening fallback if no
  `session_zero_summary.backstory`), persists and fans out the GM
  message. Client: `chatApi.skipPreplay` mirrors `endScene` (180s
  timeout). UI: a ghost "Skip to play" button next to `PhaseChip` in
  `PlayConsole.tsx`, visible only during preplay phases. Tests:
  `test_skip_preplay.py` covers 404, 409, 200 happy path, and a
  parametrized matrix over the three accepted phases.
- **Session Zero live-verification ([G-1 (d)], 2026-07-23)** — Captured against
  a fresh ``monitor-ui`` from this master checkout on UI_PORT=8123,
  the worktree backend on :8000 having been killed (with the user's
  explicit authorization — ``kill 477221 477224``). Three worlds,
  10 turns each, rich opening line per world. Session Zero fires
  exactly 4 ``metadata.phase=session_zero`` GM messages in all 3
  worlds, with transition to ``active_play`` (Death in Space, VtM V20)
  or ``char_creation`` (Fallout 2d20) at GM turn 5. The path:
  cap=4 + rich-intro seed consumes 1 answer → effective budget 3
  questions. Compared to the pre-G-1 baseline (7-question cap, 6:2
  split, ~7–8 GM turns to active_play), this is a 43%
  session_zero GM-turn reduction on every world. Raw transcripts and
  raw JSON phase arrays in
  ``docs/testing/live_verification_g1_2026-07-23.md``.
- **Session Zero cap + premise-aware budget ([G-1 (a)+(b)], 2026-07-23)** —
  `DEFAULT_MAX_QUESTIONS` dropped 7 → 4 in
  `session_zero_loop.py:42`. The hardcoded `max_questions=7` literal in
  `chat_loops.py:302` (and the two `total_questions` fallbacks at
  `:734,:1000`) replaced with the imported `DEFAULT_MAX_QUESTIONS`
  constant — eliminates the prior drift between loop default and
  API-facing fallback. Prompt text in `session_zero.py:224,250,268`
  bumped from "5-7"/"7" to "2-4"/"4". Premise-aware budget: when no
  persona is attached but the player's first `user_content` is
  non-empty, it seeds as a single consumed answer — no new LLM call —
  shrinking the budget from 4 → 3 for the rich-intro case
  (matching the docs/STATUS.md ≤3 target). Behavior test
  `TestSessionZeroState.test_default_state` and the
  `total_questions` assertion in `TestSessionZeroStart` updated;
  `test_session_zero_prompts` fixtures left intact (prompt-test
  data, not assertions).
- **Module-intro analyzer extraction ([G-2 (b)], 2026-07-23)** — New
  `ModuleIntroExtractionSignature` / `ModuleIntroExtractionModule`
  (HEAVY) in `packages/agents/src/monitor_agents/analyzer/analyzer.py`,
  immediately below `SectionSummaryModule`. Inputs: `sections_context`
  (first ≤6 page-ordered sections formatted as `## heading + body`,
  bounded to 4000 chars/section), `source_name`. Output: `intro_text`
  (verbatim, or empty if no authored intro). Wired in
  `Analyzer.__init__` as `self._module_intro_extractor`. New
  `_extract_module_intro` helper short-circuits ``""`` for any
  non-`ADVENTURE_MODULE` pack so the HEAVY LLM call never fires on
  rulebooks. Length floor (40 chars) prevents a one-line quote from
  short-circuiting the system's cold open. LLM failures warn-and-continue
  (plan mandate). Called once per ingest (after Phase 5, before
  `_assemble_and_finalize`); result threads through as
  `KnowledgePackUpdate(intro_text=…)`. Test:
  `TestExtractModuleIntro` (7 cases) + `TestFormatFirstNSections`
  (4 cases) in `test_module_intro_extraction.py`.
- **Authored-module-intro openings ([G-2 (a)+(c)+(d)], 2026-07-23)** —
  `KnowledgePack` schemas gain `intro_text` (`max_length=8000`,
  persisted via `_convert_knowledge_pack_doc` and propagated through
  `KnowledgePackUpdate` patches). `build_gm_opening`'s fresh-session
  path now resolves `session["pack_id"]` → `mongodb_get_knowledge_pack`
  → `pack.intro_text` and returns it verbatim when >40 chars, ahead
  of the resume-recap and generated cold-open branches. Resume keeps
  priority for its recap branch. Tests:
  `TestBuildGmOpeningModuleIntro` in
  `test_build_gm_opening_module_intro.py` (7 cases) + 6 schema
  round-trip cases in `test_knowledge_pack_artifacts.py`.
- **Dice-mode default outside web UI ([G-3], 2026-07-23)** — `play_mode` now
  defaults to `"narrative"` system-wide (API schemas `chat_schemas.py`,
  CLI `play.py` `--mode`, and 3 read-path fallbacks in `chat.py` /
  `chat_loops.py`). Web UI default was already this; the flip brings
  CLI / API / read-paths in line. Engine defaults (resolver,
  scene_loop, gm_agent, gm_awareness) intentionally NOT flipped —
  every production caller passes `play_mode` explicitly, so a global
  flip would touch hot paths for no behavior gain. Tests:
  `TestPlayModeDefault` in `packages/ui/backend/tests/test_session_api.py`.
- **PDF structure cache + VtM legacy fix ([G-8 (d)+(e)], 2026-07-23)** —
  (d): ``extract_pdf_structure`` in
  ``packages/data-layer/src/monitor_data/tools/ingest_tools/pdf_processing.py``
  now wraps an in-memory SHA-256 LRU (4-entry cap). Cache key is the
  full ``hashlib.sha256(pdf_bytes).hexdigest()``; ``_deep_copy_sections``
  builds per-call fresh ``SectionBlock`` instances so caller
  mutations don't bleed. 4 tests pin cache hit / mutation isolation /
  cache miss / LRU eviction. (e): ``scripts/fix_vtm_seed_creation_steps.py``
  operational fix for the legacy VtM seed (``a227676a-…``) — preconditions
  asserted (doc exists, ≥5 steps, step titles match the expected
  mapping), dry-run by default, exits 2 on precondition failures and
  0 on clean dry-run / successful apply / no-op idempotent re-run.
  Apply path flips the two wrong step_types in place + stamps
  ``hand_authored: True`` so the G-8(c) gate finds provenance later.
- **Game-system provenance gate ([G-8 (c)], 2026-07-23)** —
  `mongodb_create_game_system` in
  `packages/data-layer/src/monitor_data/tools/mongodb_tools/game_systems.py`
  now raises ``ValueError`` when neither ``source_document_id``
  (ingested) nor ``hand_authored`` (deliberately curated) is set.
  Production paths already comply: ingestion sets
  ``source_document_id``; the UI hand-author editor sets
  ``hand_authored=True`` (entities.py:605). Direct callers updated:
  ``test_create_game_system_success`` (contract test now supplies
  ``source_document_id``); ``tests/e2e/conftest.py`` + ``test_03_game_system.py``
  (set ``hand_authored=True``); ``scripts/seed_game_systems.py``
  (stamps ``hand_authored: True`` on its raw dict even though it
  bypasses the tool). New tests:
  ``test_create_game_system_without_provenance_raises`` +
  ``test_create_game_system_with_hand_authored_succeeds`` in
  ``test_game_system_tools.py``.
- **Ingestion residual (a)+(b) ([G-8], 2026-07-23)** — silent skip events in
  `_build_typed_list` now threaded through every wrapper via
  `label=`/`skipped=` keyword args; `save_game_system(..., job_id=...)`
  appends a ≤400-char summary to the parent `IngestionJob.warnings`.
  Power/subsystem merge now propagates `source_ref` and `formula` to
  `GameRule` (was hardcoded `None`; provenance silently dropped). Tests:
  `TestBuildTypedList.test_skip_list_records_*` and three new `job_id`
  cases in `TestSaveGameSystem`.

## Not shipped / open gaps (verified 2026-07-23; renumbered 2026-11-09)

**Product boundary (decided 2026-11-07): MONITOR supports narrative and
narrative-weighted systems only.** Mechanical-system work is rejected, not
deferred — see the boundary note at the top of
`docs/architecture/GAP_REMEDIATION_PLAN.md`. In particular the VtM 20th
re-ingestion is dropped, and the ungrounded legacy "5th Edition" seed is
therefore **retired rather than relabelled** (no properly-sourced replacement
is coming). Existing mechanical support in the codebase stays as it is; this
is a scoping decision about what gets built next, not a teardown.

Tracked in `docs/architecture/GAP_REMEDIATION_PLAN.md`. Summary:

1. **Session Zero length ([G-1 fully shipped 2026-07-23])** —
   `DEFAULT_MAX_QUESTIONS` lowered 7 → 4; prompt text in `session_zero.py`
   updated ("Typically 4"; "after 2-4 substantive answers"); chat-loop
   premise-aware budget seeds the player's opening message as one consumed
   answer when no persona is set. Skip-preplay endpoint
   `POST /api/chat/{session_id}/skip-preplay` accepts
   {awaiting_character, session_zero, char_creation} (409 otherwise),
   pops both loop caches, sets phase to active_play, generates a
   prologue, and fans out a GM message; corresponding
   `chatApi.skipPreplay` in `api.ts` and a "Skip to play" ghost button
   in `PlayConsole.tsx` (next to `PhaseChip`). **(d) live-verification
   captured 2026-07-23 against a fresh master checkout backend (port
   8123) across Death in Space / Fallout 2d20 / VtM V20. Session Zero
   fires exactly 4 GM messages in all 3 worlds, with transition to the
   next phase (``active_play`` for narrative worlds, ``char_creation``
   for game-system worlds) at GM turn 5. Compared to the pre-G-1 baseline
   (7-question cap, ~7–8 GM turns) this is a 43% session_zero reduction
   on every world. Method + transcripts:
   `docs/testing/live_verification_g1_2026-07-23.md`.
2. **Authored-module-intro openings (analyzer-extraction now wired)** —
   schema + persistence + precedence branch + analyzer extraction all
   shipped ([G-2 (a)+(b)+(c)+(d)], 2026-07-23). New
   `ModuleIntroExtractionSignature` + `ModuleIntroExtractionModule`
   (HEAVY) in `packages/agents/src/monitor_agents/analyzer/analyzer.py`; wired in `Analyzer.__init__` as
   `self._module_intro_extractor`. `_extract_module_intro` gates on
   `pack_type == ADVENTURE_MODULE`, caps at first 6 sections, requires
   >40 chars, warns-and-continues on LLM failure. Called once per
   adventure-module ingest (after Phase 5; result threaded into
   `_assemble_and_finalize` → `KnowledgePackUpdate(intro_text=…)`).
   Existing packs get `intro_text=None` until re-ingested.
3. **Dice-mode default outside web UI** — shipped [G-3], 2026-07-23. API
   schemas + CLI `--mode` + 3 read-path fallbacks (`chat.py:234`,
   `chat_loops.py:142,:214`) now default to `"narrative"`. Engine-internals
   defaults (resolver / gm_agent / gm_awareness / scene_loop) intentionally
   untouched — all production callers pass `play_mode` explicitly
   (verified grep).
4. **Co-Pilot field validation** — CF-1…CF-15 are code-level done on the web `/gm`
   surface (see the GM Assistant sections above); the CLI `monitor copilot` was dropped
   (web-only, DOC-1). **Open: the G11 human table test has never run**, and it gates
   calling EPIC 7 complete; the CF-10 audio live pass (phase 5) is also open. Plans:
   `docs/architecture/GM_ASSISTANT_MODE_PLAN.md`,
   `docs/architecture/gm-assistant-gap-plans/G11-table-test.md`.
5. **Portable character templates (P&F §6)** — **Phase 1 shipped 2026-11-07**
   (data-layer contract): a `CharacterTemplate` schema (name, concept,
   personality, backstory beats, voice, portrait, first message, GM notes —
   explicitly no stats/skills/world binding) plus create/get/list/update/
   delete/usage tools registered as MCP tools, stored in the existing
   `characters` collection with an `is_template` marker and excluded from the
   character list; HTTP surface at `/api/characters/templates`. **Phase 2
   shipped 2026-11-07**: personas carry the same `voice`/`backstory_beats`
   fields, Session Zero seeds from them (plus a template's `concept`), the
   CharacterEditor edits them, and the setup picker offers templates with
   their voice and beat count plus a "New character template" flow. **Phase 3
   shipped 2026-11-07**: a template now drives the character creation seed
   (name/concept/personality/voice/backstory — the template wins over the
   Session Zero summary) and its beats are drafted into a prose backstory.
   Only prose is seeded — mechanics always come from the game system or the
   player, which is why templates carry no stats.
   (`EntityTemplate` is NPC-generation only and stays separate.)
6. **Autonomous PC (PC-Agent)** — no implementation. (The P-21 ID was reused for
   downtime/progression, which shipped.)
7. **Ingestion residuals (partial — [G-8 (a)+(b)+(c)+(d)+(e)] shipped 2026-07-23)** —
   (a)+(b): `_build_typed_list` skip events surfaced via
   `save_game_system(..., job_id=...)` → `IngestionJobUpdate.warnings`;
   powers/subsystems merge propagates `source_ref`/`formula`. (c):
   `mongodb_create_game_system` rejects any `GameSystemCreate` missing
   both `source_document_id` and `hand_authored`. (d): in-memory SHA-256
   LRU cache on `extract_pdf_structure` (4-entry cap, copy-on-return)
   so re-ingest within a process doesn't reparse the same PDF. (e): a
   one-off operational script `scripts/fix_vtm_seed_creation_steps.py`
   that rewrites the legacy VtM seed's `steps[3].step_type` (`choose_class`
   → `choose_disciplines`) and `steps[4].step_type` (`choose_skills` →
   `choose_background`) via direct `update_one` (the tool choke rejects
   `is_builtin` docs) + `$set: hand_authored: True`. Dry-run by default;
   asserts the doc exists, has ≥5 steps, and titles match before
   applying.
8. **CanonKeeper depth** — **Phases 1, 2 and 3 shipped 2026-11-07** (no
   behaviour change, no rejections). Phase 1 (measurement only):
   implication-level detection as
   `ImplicationContradictionSignature`/`ImplicationContradictionModule`
   (`canonkeeper/verification.py`) with an auditable `implications` field, a
   new additive `ContradictionType.IMPLICATION_CONFLICT` (HIGH severity, never
   CRITICAL), `CanonKeeper.implication_conflict_flags()` (advisory, flag-only)
   and the FP-measurement script `scripts/eval_canonkeeper_depth.py`. The check
   is **off by default** (`CANONKEEPER_IMPLICATION_CHECK_ENABLED`, default
   false) until its false-positive rate is measured against committed material
   in a populated universe — this environment has no committed proposals, so
   the rate is still unmeasured. Phase 2 (advisory flagging): deterministic
   state-transition rules (`canonkeeper/transition_rules.py` — terminal-tag
   finality, explicit complement pairs, explicit `override_reason` escape
   hatch) stamp `needs_review`/`review_reason` on the proposal through a
   CanonKeeper-only MCP tool; the shared review model, the review workbench and
   the canon-review panel render a "Needs review" badge, and the workbench
   filters flagged proposals (`?review=flagged`). Phase 3 (hard rejection) is
   implemented but **opt-in and off** (`CANONKEEPER_REJECT_TRANSITION_VIOLATIONS`,
   default false) — the rules are deterministic but the tag vocabulary reaching
   them is GM/game-system driven, and the rules are near-dormant in the play
   loop, so the rejection path waits for the measured false-positive rate.
   The deterministic half now has that rate, measured hermetically against a
   synthetic narrative corpus: **0/12 false positives, 3/3 detections**
   (`canonkeeper/synthetic_corpus.py`, pinned by a test). The implication
   check was then measured too (`qwen2.5:7b`): **0/16 false positives (0%)
   but only 2/8 detections (25%)** — the FP gate is met, but the check misses
   three out of four real contradictions, so hard rejection stays off and the
   follow-up work is recall rather than enforcement. Record:
   `docs/testing/canonkeeper_depth_measurement_2026-11-07.md`.
   `scripts/eval_canonkeeper_depth.py` now reports that rate for both checks
   (implication + deterministic rules) but still needs a populated universe to
   run against. Still open: switching Phase 3 on once measured.
   **Updated 2026-11-11 (G08):** the 25% figure above was measured over
   eight hand-written cases, which was too small to act on. The per-class
   corpus and harness (`canonkeeper/recall_corpus.py`,
   `scripts/eval_canonkeeper_recall.py`) measure recall per class of
   violation; per-candidate checking reaches 100/100/100/83% across
   direct-negation / status-antonym / timeline / reasoning-chain classes
   with a 5.0% false-positive rate. The CF-8 accept path now warns on a
   direct contradiction and requires an explicit override reason, and hard
   rejection is available per owner (off by default). Record:
   `docs/testing/canonkeeper_recall_measurement_2026-11-11.md`.

## Latency

Known: complex turns take multiple serial LLM calls (10s+ measured). **Target is
< 40s per turn at p95** — the dedicated plan is
`docs/architecture/LATENCY_OPTIMIZATION_PLAN.md`. The target is now enforced:
every turn emits `SCENE_TURN_MS` and warns `TURN_OVER_TARGET` past
`MONITOR_TURN_LATENCY_TARGET_S` (default 40), and
`scripts/measure_turn_latency.py` measures p50/p95 live against the target.
Implemented there: wrap-up steps parallelized (`asyncio.gather` in the
wrap-up router), improvise-lookup role override (`MONITOR_GM_IMPROVISE_ROLE`)
plus `GM_LOOKUP_LATENCY` logging past the 30s lookup budget, and an opt-in
narrator skip for simple Q&A turns (`MONITOR_NARRATOR_SKIP_SIMPLE_TURNS`).
Still unscheduled: classifier-based route matching, merging the narrator
compat check into the refine call (see the plan, section 4).
**No p50/p95 measurement has been recorded yet** (as of 2026-11-30): the target is
enforced by a warning in code, but whether turns meet it is unmeasured. Run
`scripts/measure_turn_latency.py` against a live stack and record the result in
`docs/testing/`.

## Deferred (formal)

- Whole-repo mutation score (tooling incompatible with async stack; only the local diff check exists).
- Autonomous PC (see gap 6; G-7 in `GAP_REMEDIATION_PLAN.md`).
- Remaining latency candidates (classifier route matching, narrator merge) — see
  `docs/architecture/LATENCY_OPTIMIZATION_PLAN.md` section 4.

## Doc map for status

- Play & Forge direction: `docs/architecture/PLAY_AND_FORGE_DIRECTION.md` (per-section status markers)
- Character templates / GM conditioning: `docs/architecture/CHARACTER_TEMPLATES_AND_GM_CONDITIONING_PLAN.md` (Q1–Q3 reconciled)
- Ingestion audit: `docs/architecture/INGESTION_PIPELINE_AUDIT.md` (20/24 items done, per-finding status)
- Gap remediation plan: `docs/architecture/GAP_REMEDIATION_PLAN.md`
- GM Assistant (Co-Pilot) mode plan: `docs/architecture/GM_ASSISTANT_MODE_PLAN.md`
- Forge (World Design) mode plan: `docs/architecture/FORGE_MODE_PLAN.md`

> Note: `docs/blog/post-09-current-state/draft.md` describes the system as of June 2026
> and is kept as a dated snapshot — several of its "what's missing" items have since
> shipped. Do not treat it as current status.

## Live Play test of both narrative systems (2026-12-01, fixed 2026-12-04)

Real Play as a logged-in user against MiniMax (GM) and local Ollama
(embeddings), Narrative Weighted and Narrative Pure. Found on 12-01, fixed and
re-played live on 12-04; every fix has a test that fails on the old code.

**Fixed:**
- Axiom listing ignored its universe filter (WHERE after OPTIONAL MATCH), so
  another tenant's axioms steered a world's opening.
- Typed "begin story" was a 500 in real auth mode (principal not passed).
- Weighted targets: the GM's meet-or-beat DC was used directly as the
  roll-under target (standard 12, harder = easier). Standard now sits on the
  base 10, moved against difficulty within the +/-3 ladder.
- Narration contradicted the dice: the refine prompt received only the word
  "success" (no draft, no roll, no divergence anchor). Outcome, draft, the
  player's action and any pending roll now reach it; trivial turns succeed;
  a proposed roll is narrated as undecided.
- Resources seeded 0/0: the systems' `calculation` starting amounts were
  ignored. Weighted now starts Stress 3/3, Momentum 1/1; Pure Resolve 3/3,
  Momentum 2/2.
- Spurious conditions ("hasted", "blessed" on every success): triggers were
  matched against the label "success_level:success" with a 0.40 cut inside
  the embedding noise band. Now the turn text, at 0.48, measured by
  `scripts/eval_condition_triggers.py` (ordinary turns peak 0.473, real
  conditions 0.498+). The margin is narrow; a typed model judgment (or a
  narrator output field) would be sturdier.
- Session Zero confirmation: natural wording ("Yes, that's all fine. Let's
  begin.") is judged by a typed model call; the phrase list is the fast path.
- The start question called the game system "the world"; it now gets the
  world's name separately.

Also fixed after review: number-gated condition triggers ("HP drops to 0")
are decided by the tracked number, so the 0.48 cut cannot silence them; an
empty GM draft (degraded GM call) no longer drops the dice result. Natural
1 / 20 on roll-under are unit-tested, not yet seen live. Seen live on
12-04: proposed rolls narrated as undecided and then resolved as rolled
(success on 2, partial on 12, failure on 16); trivial and Pure turns succeed.

**Open:**
- A proposed roll auto-resolves on the player's *next* message even when that
  message is a different action (the roll then decides the new action). The
  same happens after a partial success: the next action is consumed as the
  answer to the hidden "choose your cost" prompt.
- When the refine call fails, the GM's pre-roll draft ships verbatim, which can
  still contradict the roll.
- The GM picked PRE (Presence) for climbing a mast in the storm.
- "I roll" with no roll pending is treated as a declared outcome (success).
- A GM-turn failure is shown to players as "the GM is gathering their
  thoughts"; the cause is only in metadata.
- Campaigns cards show an unexplained "needs review" badge.
- Setup: a fresh install needs a chat provider *and* an embedding provider and
  model pair (`seed_ollama_embedding_provider.py`,
  `sync_pair_from_defaults.py`); nothing tells a new admin. The env-seeded
  `minimax-light` profile uses model `M2-her`, which MiniMax answers with 404.
