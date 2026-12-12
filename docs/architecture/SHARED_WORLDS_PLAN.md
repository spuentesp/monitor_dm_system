# Shared Worlds Plan (multi-tenancy phase 2)

> **Status:** deferred 2026-12-01: the user chose a marketplace (publish and import copies)
> instead of live shared editing — see [MARKETPLACE_PLAN.md](MARKETPLACE_PLAN.md). Kept for
> when co-GM sharing is wanted. Originally proposed 2026-11-30.
> Builds on [MULTI_TENANCY_PLAN.md](MULTI_TENANCY_PLAN.md) (phase 1: strict private
> tenancy, done). Phase 1 decision D6 ("no speculative multiplayer schema") still holds:
> this plan adds sharing of *authoring and canon*, not several players in one live scene.

## 1. Goal

Today every multiverse and world has exactly one `owner_id`. Nobody else can
see it: a foreign ID returns the generic 404 (D4). The goal is to let an owner
share a world, or a whole multiverse, with other accounts. Typical cases are a
co-GM who builds and runs the campaign with them, or a small group that keeps
one shared setting.

## 2. Decisions needed (recommendation first)

| # | Question | Recommended | Alternatives |
|---|---|---|---|
| Q1 | Unit of sharing | **Membership on a multiverse or a world.** An owner adds members with a role. A multiverse membership covers all its worlds. | Organizations or workspaces that own resources (bigger change: ownership moves from user to org everywhere). |
| Q2 | Roles in the first release | **`owner` and `co_gm` only.** A co-GM can read and write everything in the world (canon, stories, Forge, proposal review). They cannot delete the world, transfer it, or manage members. | Add `player` and `viewer` now. Both need GM-secret filtering (see Q3). |
| Q3 | Hidden information | **Out of scope for the first release:** co-GMs see everything. A `player` role comes later, together with per-fact visibility (GM-only canon, GM notes, plot hooks). | Build visibility filtering now. That touches every read path and the retrieval/RAG layer. |
| Q4 | What stays personal | **Chat/play sessions, knowledge packs, ingestion jobs, character cards/templates and prompt collections stay owned by their creator.** A co-GM can *apply* their own pack into a shared world. | Make sessions and packs world-scoped (a co-GM could then read another member's chat transcripts). |
| Q5 | Who pays for LLM calls | **The acting user**, as today (`monitor_data/usage.py` records per acting owner). | Bill the world owner. |
| Q6 | How members are added | **By username or email of an existing account.** A signup invite can carry a pending world membership, so one link both creates the account and joins the world. | Existing accounts only. |

Orgs (the Q1 alternative) can be layered on later. An org would become a
second kind of principal that a membership row points to, so choosing
memberships now does not block it.

## 3. Design (assuming the recommendations)

### 3.1 Data model (additive, no destructive migration)

Postgres, a new migration in `monitor_data.db.postgres`:

```sql
CREATE TABLE world_memberships (
    scope_type  TEXT NOT NULL CHECK (scope_type IN ('multiverse','world')),
    scope_id    TEXT NOT NULL,          -- multiverses.id or worlds.id
    user_id     UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role        TEXT NOT NULL CHECK (role IN ('co_gm')),
    added_by    UUID REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (scope_type, scope_id, user_id)
);
CREATE INDEX idx_world_memberships_user ON world_memberships(user_id);
```

`owner_id` stays the single owner and needs no membership row. A deployment
running phase 1 (e.g. the first Fly deploy) upgrades in place.

### 3.2 One access function replaces "is owner"

All enforcement already funnels through a few registry calls:

- `world_get_for_owner` / `multiverse_get_for_owner` / `multiverses_list` /
  `worlds_list`: 31 call sites.
- `tenancy._registry_owns_universe`, used by every `assert_*_write` tool guard.
- the owned-ID predicates in `routers/search.py` and `routers/graph.py`.

Add to `PostgresClient`:

- `world_access(world_id, user_id) -> Role | None`: owner, a world
  membership, or a membership on the world's multiverse.
- `multiverse_access(mv_id, user_id) -> Role | None`.
- `accessible_world_ids(user_id) -> set[str]`, for list and search scoping.

Then:

- **Tool guards:** `_registry_owns_universe` becomes "has a role that may write".
- **Route resolvers:** universe- and multiverse-rooted resolvers in
  `monitor_ui/ownership.py` accept members. Destructive and administrative
  routes (delete world/multiverse, transfer, membership management, fork into
  another owner) use a new `require_world_owner` instead.
- **Listings, search, graph:** use `accessible_world_ids`.
- **Rootless creator-owned docs (Q4):** unchanged. They keep their direct
  `owner_id == principal` checks (10 sites in the backend).
- **D4 unchanged:** a non-member still gets the generic 404. A member whose
  role is too low for an action gets 403, because they already know the world
  exists.

No caching of access decisions, so revoking a member takes effect on their
next request. An open WebSocket re-checks on each turn, as ownership does today.

### 3.3 Canon and agents

- CanonKeeper stays the only Neo4j writer. Co-GM proposals go through the same
  `ProposedChange` queue. Owner and co-GMs can review and accept. The audit
  trail records the acting user, not only the world owner.
- Loops bind the **acting** user in the owner context. Loops that today copy
  `owner_id` from the session doc keep it, because sessions stay personal (Q4).
- The per-user Conversatory universe is never shareable.

### 3.4 API and UI

- `GET/POST/DELETE /api/universes/{id}/members` and the multiverse equivalent:
  owner only (list members: owner and co-GMs).
- A "Members" panel on the world and multiverse pages in Forge: add by
  username or email, remove, and a "Shared with you" badge on lists.
- Signup invites gain an optional pending membership (Q6).

## 4. Phases

| Phase | Work | Gate |
|---|---|---|
| S0 | Decisions in §2 recorded here | user sign-off |
| S1 | Migration + `world_access` / `multiverse_access` / `accessible_world_ids` + unit tests | hermetic suite green |
| S2 | Swap the 31 registry call sites, tool guards, search/graph predicates. Add `require_world_owner` on destructive routes | cross-tenant suite still green with **no** memberships (proves no regression) |
| S3 | Membership API + audit of membership changes | route-coverage test lists the new routes |
| S4 | Forge Members panel, "Shared with you", invite-with-membership | vitest + Playwright page smoke |
| S5 | Extend `test_cross_tenant.py` and `scripts/live_tenancy_smoke.py` with a member stage (see §5) | weekly integration green |
| S6 | Docs: MULTI_TENANCY_PLAN §4, STATUS, use-case YAMLs SYS-13/14 | — |

## 5. Tests that must exist

- A non-member gets 404 on every world-rooted route and tool. The existing
  sweep is re-run with a member present in another world.
- A co-GM can read and write canon, stories and Forge content, review
  proposals, and run play. Their LLM usage is charged to themselves.
- A co-GM gets 403 on delete, transfer and member management, and cannot read
  another member's chat sessions, packs or jobs.
- Revoking a membership blocks the next HTTP request and the next WebSocket turn.
- A multiverse membership grants all its worlds, including ones created later.
  A world membership does not leak siblings.
- Tool-boundary guards accept a member in context and refuse a non-member when
  the HTTP guard is bypassed.

## 6. Out of scope

Several players in one live scene, the `player`/`viewer` roles with hidden
information, organizations owning resources, billing, and database row-level
security.
