# Marketplace Plan — publish and import worlds and characters

> **Status:** M1–M4 implemented (2026-12-01): code, hermetic tests and a live-smoke stage.
> **Not yet verified against a live stack** — the world-export Cypher has not run on a real
> Neo4j (no Docker in the dev environment that day). See §8. Use cases: **MP-10** (publish to the
> marketplace) and **MP-11** (browse and import from the marketplace), EPIC 10.
> Supersedes [SHARED_WORLDS_PLAN.md](SHARED_WORLDS_PLAN.md) (deferred).

## 1. What it is

A signed-in user can publish one of their **worlds**, **characters** or
**character templates** to a marketplace. Any other signed-in user can browse
the listings and **import** one. An import is an independent copy owned by the
importer. Nothing is shared live: the publisher's source and the importer's
copy never affect each other after publishing.

## 2. Decisions (user, 2026-12-01)

| # | Decision |
|---|---|
| D1 | Listing kinds: `world`, `character` (standalone character), `character_template`. |
| D2 | A listing is a **frozen copy taken at publish time**. To update it, the publisher republishes. Unpublishing hides the listing; copies already imported stay. |
| D3 | Content extracted from ingested documents **may be published if the publisher attests** they have the right to share it. The attestation (user, time, statement) is stored on the listing. |
| D4 | An imported world arrives **committed** through CanonKeeper (still the only Neo4j writer). There is no pending-review step. |
| D5 | Browsing and importing need a signed-in account. There are no public pages. |
| D6 | The old `/api/ingest/packs/public` gallery is retired. It returned full pack contents, including summaries of ingested text, to any signed-in user, and no UI used it. |

## 3. Model

A new rootless Mongo collection, `marketplace_listings`:

| Field | Notes |
|---|---|
| `listing_id` | UUID |
| `owner_id` | publisher (server-stamped) |
| `kind` | `world` \| `character` \| `character_template` |
| `title`, `summary`, `tags` | shown on cards |
| `status` | `published` \| `unlisted` (by owner) \| `removed` (by admin) |
| `payload` | the sanitized frozen copy (see §4) |
| `contains_ingested` | true when any item came from an ingested document |
| `attestation` | `{statement, by, at}`, required when `contains_ingested` |
| `source_ref` | publisher's source id, **never returned to other users** |
| `import_count`, `created_at`, `updated_at` | |

**Guards** (a dedicated resolver; the owner-only resolvers are not loosened):

- List and detail: any signed-in user sees `published` listings. The owner also
  sees their own unlisted listings. Any other case returns the generic 404 (plan D4).
- Update, unlist and republish: owner only. Remove: admin only.
- Import: any signed-in user, for `published` listings only.

Each import copies the payload into a **new object owned by the importer**,
then runs the existing creation path. The importer never touches the
publisher's character, pack or world.

## 4. Payloads — an allowlist sanitizer

Each payload is built from explicitly named fields. Never dump a whole document.

- **character_template:** name, concept, personality, backstory_beats, voice,
  first_message. Excluded: `gm_notes`, ids, owner and timestamps.
- **character:** the portable card fields (name, description, personality,
  scenario, first message, example dialogue, tags, creator notes, voice,
  backstory beats). Excluded: memories, conversations, incarnations, world
  links, ids and the owner.
- **world:** a pack-shaped copy of the world's canon. Entities (with
  `is_archetype` preserved), facts, axioms and relationships, with
  relationships keyed by a payload-local index rather than world ids. Excluded:
  stories, scenes, sessions, chat, memories, GM notes, evidence and source
  refs, document, job and storage ids, and the game-system id.
- **Portraits:** not copied in the first slice (the URL is dropped). Copying
  them into the listing and the importer's storage comes later.
- A test publishes as user A and asserts none of A's ids (user, multiverse,
  universe, entity, document, job, scene) appear anywhere in the payload.

## 5. Phases

| Phase | Scope |
|---|---|
| M1 | Listing schema, data-layer tools (create/get/list/update/remove/increment), sanitizer for templates and characters, routes, guards, import for templates and characters, retire `/packs/public`, tests (unit + cross-tenant + route coverage). |
| M2 | World export to a payload, import into a new world owned by the importer (CanonKeeper commit), round-trip test (instances vs archetypes, axioms, relationships including duplicate names), provenance detection + attestation. |
| M3 | Frontend: Marketplace page (browse, filter by kind, detail, import), Publish dialog on world, character and template pages (preview counts, attestation checkbox), "My listings". vitest + Playwright smoke. |
| M4 | `live_tenancy_smoke.py` marketplace stage, docs (STATUS, MULTI_TENANCY_PLAN, use-case YAMLs MP-10/MP-11). |

## 6. Tests that must exist

- B can browse and import A's published listing. The copy belongs to B.
- B gets 404 on A's source world, character, template and pack, and on A's
  unlisted listing. B cannot update or unlist A's listing.
- A cannot see B's copy. A deleting or editing the source leaves B's copy and
  the listing unchanged.
- An admin can remove a listing. A removed listing is invisible to everyone
  except admins.
- Publishing content with ingested provenance without an attestation is
  refused (422).
- World round trip: counts, names, `is_archetype`, relationship endpoints and
  axioms survive.

## 7. Out of scope (for now)

Ratings, comments, paid listings, versioned listings, portraits/images,
lorebook, tone and random tables in world payloads, and public (signed-out)
browsing.

## 8. Implementation status (2026-12-01)

| Phase | State |
|---|---|
| M1 | Done: listings, sanitizers, routes, guards, character/template publish + import, `/packs/public` retired. |
| M2 | Done: `neo4j_export_world_canon` (excludes only retconned/player-meta — CanonKeeper commits many items as `proposed`), world payload builder/cleaner, `CanonKeeper.import_world_payload`, attestation (Source edges or ingestion history), 12 MB payload limit. Round-trip test against an in-memory graph that validates every call with the tools' own create schemas. |
| M3 | Done: `/marketplace` page, Publish dialog, entry points (Forge world panel, Light RP character menu, template editor), sidebar. |
| M4 | Done: `marketplace` stage in `scripts/live_tenancy_smoke.py` (hermetic test runs it with mongomock); docs. |

Still open:

- **Live verification:** run the smoke (all stages) and publish/import one real world against a stack with Neo4j. The export Cypher (`EXISTS {}` subqueries, the relationship match) is covered only by row-mapping tests.
- A failed world import leaves the (partial) new world in the importer's account; there is no automatic rollback.
- Browse responses load each listing's full payload to compute world counts; storing counts at publish time and projecting the payload out of list queries would make large catalogs cheaper.
- Ingested-content detection is conservative (Source edges, ingestion jobs, or pack/ingestion proposals on the world). Worlds forked from an ingested world keep their ingestion records in prefixed collections, which the check does not read.- Out of scope as before: portraits, lorebook/tone/random tables in world payloads, ratings, versions.
