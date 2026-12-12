# MONITOR Use Cases

> Complete use case catalog organized by functional category. **Now split into digestible files by epic.**
>
> For product vision, objectives, and epic definitions, see the [documentation map](./_index.md).

---

## System Overview

**MONITOR** is a narrative intelligence system that operates in three modes:

| Mode | Description |
|------|-------------|
| **World Architect** | Build and maintain fictional worlds from structured/unstructured sources |
| **Autonomous GM** | Run full solo RPG experiences with turn-by-turn narration |
| **GM Assistant** | Support human-led campaigns by recording, tracking, and analyzing |

See the [documentation map](./_index.md) for core objectives (O1-O5) and epics (EPIC 0-11).

> **Note:** The CLI examples in this file describe the intended user-facing workflow surface. The currently wired command set in the repo may be smaller; `packages/cli/src/monitor_cli/main.py` is the implementation source of truth for what is live today.
>
> **Implementation reality (April 2026):** the live play surface is the web chat API in `packages/ui/backend/src/monitor_ui/routers/chat.py`, which bootstraps sessions and dispatches into `SceneLoop` / `WorldBuildingLoop`. Historical implementation notes that mention an `Orchestrator` should be read as **session bootstrap + LangGraph loops**, not as a monolithic agent class. `monitor play` remains the target CLI UX; `monitor playtest` is the current CLI path for end-to-end autonomous-GM validation.

---

## Use Case Categories

| Category | Code Range | Description | File |
|----------|------------|-------------|------|
| **DATA LAYER** | `DL-1` to `DL-26` | Canonical data access and MCP interfaces | [epic-0-data-layer-DL/](use-cases/epic-0-data-layer-DL/) |
| **PLAY**       | `P-1` to `P-21`   | Core gameplay loop — narration, scenes, actions | [epic-4-autonomous-gm-P/](use-cases/epic-4-autonomous-gm-P/) |
| **MANAGE**     | `M-1` to `M-35`   | World administration — CRUD for all entities | [epic-1-world-M/](use-cases/epic-1-world-M/) |
| **QUERY**      | `Q-1` to `Q-11`   | Canon exploration — search, browse, ask | [epic-6-timeline-Q/](use-cases/epic-6-timeline-Q/) |
| **INGEST**     | `I-1` to `I-17`   | Knowledge import — documents, extraction, curation, synthesis | [epic-2-ingestion-I/](use-cases/epic-2-ingestion-I/) |
| **IDENTITY**   | `M-31` etc.       | Identity and persona management | [epic-3-identity-M/](use-cases/epic-3-identity-M/) |
| **VERSIONS**  | _no UC id_        | Character Versions — per-universe incarnations (no cross-incarnation leak); see [CHARACTER_VERSIONS.md](use-cases/epic-3-identity-M/M-31/CHARACTER_VERSIONS.md) | — |
| **SYSTEM**     | `SYS-1` to `SYS-12` | App lifecycle, config, session | [epic-11-system-SYS/](use-cases/epic-11-system-SYS/) |
| **CO-PILOT**   | `CF-1` to `CF-15` | Human GM assistant features | [epic-7-copilot-CF/](use-cases/epic-7-copilot-CF/) |
| **STORY**      | `ST-1` to `ST-7`  | Planning & meta-narrative tools | [epic-8-planning-ST/](use-cases/epic-8-planning-ST/) |
| **RULES**      | `RS-1` to `RS-8`  | Game system definition — stats, skills, mechanics | [epic-5-rules-RS/](use-cases/epic-5-rules-RS/) |
| **PACKS**      | `MP-1` to `MP-11` | Multiverse Packs — compose, apply, share worlds; marketplace (MP-10, MP-11) | [epic-10-packs-MP/](use-cases/epic-10-packs-MP/) |
| **DOCS**       | `DOC-1`           | Documentation publishing & governance | [epic-9-docs-DOC/](use-cases/epic-9-docs-DOC/) |

> The catalog evolves over time.

## Testing Expectations

- Every use case implementation must add or update unit tests that cover success and failure paths.
- End-to-end or integration tests should exercise the full flow for cross-layer interactions (e.g., CLI → agents → data-layer) where applicable.
- Pull requests that change code without touching tests should be rejected by automation (see `scripts/require_tests_for_code_changes.py` and CI gate).
- Each change must reference at least one use-case ID (DL-, P-, M-, Q-, I-, SYS-, CF-, ST-, RS-, DOC-) in commits/PR body; CI enforces this.

---

## Quick Navigation

### By Epic

| Epic | Use Cases | File |
|------|-----------|------|
| **Epic 0** — Data Layer | DL-1 to DL-26 | [epic-0-data-layer-DL/](use-cases/epic-0-data-layer-DL/) |
| **Epic 1** — World Manage | M-1 to M-35 | [epic-1-world-M/](use-cases/epic-1-world-M/) |
| **Epic 2** — Ingestion | I-1 to I-17 | [epic-2-ingestion-I/](use-cases/epic-2-ingestion-I/) |
| **Epic 3** — Identity | M-31, etc. | [epic-3-identity-M/](use-cases/epic-3-identity-M/) |
| **Epic 4** — Autonomous GM | P-1 to P-21 | [epic-4-autonomous-gm-P/](use-cases/epic-4-autonomous-gm-P/) |
| **Epic 5** — Rules | RS-1 to RS-8 | [epic-5-rules-RS/](use-cases/epic-5-rules-RS/) |
| **Epic 6** — Timeline Query | Q-1 to Q-11 | [epic-6-timeline-Q/](use-cases/epic-6-timeline-Q/) |
| **Epic 7** — Co-Pilot | CF-1 to CF-15 (CF-9…CF-12, CF-14 done; CF-10, CF-13, CF-15 proposed) | [epic-7-copilot-CF/](use-cases/epic-7-copilot-CF/) |
| **Epic 8** — Planning Story | ST-1 to ST-7 | [epic-8-planning-ST/](use-cases/epic-8-planning-ST/) |
| **Epic 9** — Docs | DOC-1 | [epic-9-docs-DOC/](use-cases/epic-9-docs-DOC/) |
| **Epic 10** — Packs | MP-1 to MP-11 | [epic-10-packs-MP/](use-cases/epic-10-packs-MP/) |
| **Epic 11** — System | SYS-1 to SYS-12 | [epic-11-system-SYS/](use-cases/epic-11-system-SYS/) |

---

## Two-Tier Hub Surface (2026-07-31 UI redesign)

The web UI is organized as a two-tier hub: a **Lobby** at `/` for picking up
play quickly, and a **Workbench** (`/forge`, `/gm`) for world-building and GM
assistance. This surface reuses existing use cases; no new UC IDs were added.
Design spec: `docs/superpowers/specs/2026-07-31-ui-two-tier-hub-design.md`.

| Surface | What it does | Backing use cases / endpoints |
|---------|--------------|-------------------------------|
| **Lobby** (`/`) | Continue-playing rail, universe card grid (playable state + latest story), New Campaign wizard | `GET /api/universes/universes`, `GET /api/chat`, `GET /api/stories` (P-, DL-) |
| **Light RP** (`/light-rp`) | Story-less 1:1 chats with roster character cards; import/export chara_card_v2 (JSON + PNG-embedded, embedded lorebook, `{{user}}/{{char}}` macros, lorebook directives) | `POST/GET /api/entities/characters/{id}/conversations` (M-31 / Character Versions). Reference: [Ecosystem Interop](./3_loops_and_systems/ecosystem_interop.md) |
| **Image generation** | "Generate portrait" on cards, "Generate scene image" in chat; images stored in MinIO, `avatar_url` holds the object key. The full flow is **generate → preview → approve** (use-as-avatar, primary/supporting reference), with optional **canon-anchoring**: editing an entity-anchored `VisualIdentity` stages a `ProposedChange` that only CanonKeeper commits. | `POST /api/image/portrait`, `POST /api/image/scene`, `GET /api/image/avatar/{id}` (`routers/image_gen.py` + `monitor_data/llm/image_providers.py`); approve/reject, visual-identities, settings, gallery under `POST/GET /api/image/assets[...]`, `/api/image/visual-identities`, `/api/image/settings`. Reference: [Image Generation](./3_loops_and_systems/image_generation.md) and [Visual Identity](./4_ontology/visual_identity.md). |
| **Configuration** (`/config`) | LLM provider registry incl. the assignable `image` role per provider | existing LLM registry UI (`/api/llm`, SYS-) |

End-to-end coverage: `tests/e2e/test_05_lobby_lightrp_image.py` (gated;
`RUN_INTEGRATION=1 RUN_E2E=1`). Future use cases recorded in the spec (light-RP
chats feeding world data, memory inspector) are intentionally not implemented.

## Co-Pilot use cases (CF-9 … CF-15)

Status: rows marked **done** are shipped (field validation pending
[G11](architecture/gm-assistant-gap-plans/G11-table-test.md)); unmarked rows
are **proposed** — each links to its gap plan in
`docs/architecture/gm-assistant-gap-plans/`. Spec files are created by the
implementing change as `status: proposed`.

| ID | Title | Plan |
|----|-------|------|
| CF-9 | Combat / initiative / HP tracker at the table — **done** ([spec](use-cases/epic-7-copilot-CF/CF-9/CF-9-specification.md)) | [G01](architecture/gm-assistant-gap-plans/G01-combat-tracker-CF-9.md) |
| CF-10 | Audio capture and transcription | [G02](architecture/gm-assistant-gap-plans/G02-audio-capture-CF-10.md) |
| CF-11 | World clock and deadline triggering — **done** ([spec](use-cases/epic-7-copilot-CF/CF-11/CF-11-specification.md)) | [G04](architecture/gm-assistant-gap-plans/G04-world-clock-CF-11.md) |
| CF-12 | Campaign-level arc recap — **done** ([spec](use-cases/epic-7-copilot-CF/CF-12/CF-12-specification.md)) | [G05](architecture/gm-assistant-gap-plans/G05-campaign-recap-CF-12.md) |
| CF-13 | Encounter difficulty estimation | [G06](architecture/gm-assistant-gap-plans/G06-encounter-balancing-CF-13.md) |
| CF-14 | Player-facing share links and export — **done** ([spec](use-cases/epic-7-copilot-CF/CF-14/CF-14-specification.md)) | [G07](architecture/gm-assistant-gap-plans/G07-player-facing-sharing-CF-14.md) |
| CF-15 | Per-character knowledge inspector | [G09](architecture/gm-assistant-gap-plans/G09-memory-inspector-CF-15.md) |
