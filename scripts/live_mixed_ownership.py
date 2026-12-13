#!/usr/bin/env python3
"""Mixed-ownership sweep against an auth-ENABLED MONITOR backend (SYS-6).

``live_leak_sweep.py`` sends user B at user A's resources with every id
pointing at A, so the first ownership check on a route hides any id the route
forgot to check. This sweep sends ONE foreign id at a time: B's own world with
A's story, B's own character with A's persona, and so on, for every id-shaped
path, query and body parameter in the OpenAPI schema.

Each probe is judged against a control (the same request with only B's ids):

- LEAK         the answer carries A's secret text
- NOT-REFUSED  the foreign id was accepted (2xx), or got past authorization
               and failed later (4xx/5xx other than 401/403/404)
- untested     the control itself is refused, so a refusal proves nothing

A NOT-REFUSED line needs a human look: a route may ignore an id it accepts.
Those already looked at are listed in ``REVIEWED`` with the reason.

Multipart forms are probed separately (``form_probes``): the router guard reads
JSON bodies only, so each form route must check its own ids.

Both users are seeded through the API and, for rows only play creates
(stories, scenes, sheets, jobs, assets), through the data layer. So run it on
a throwaway database, with the same environment as the backend:

    uv run python scripts/live_mixed_ownership.py --base-url http://127.0.0.1:8002 \\
        --admin-login admin@example.com --admin-password '…' --report mixed.json

Point the LLM providers at an address that fails fast: the sweep is about
authorization, and a model call that fails still proves the id was accepted.
Exit status is non-zero when any LEAK or NOT-REFUSED remains.
"""

from __future__ import annotations

import argparse
import json
import secrets
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from live_leak_sweep import PARAM_RE, SKIP_PATHS, Schema  # noqa: E402
from live_tenancy_smoke import (  # noqa: E402
    Report,
    SmokeContext,
    csrf_headers,
    new_state,
    stage_admin_login,
    stage_invites_signup,
)

REFUSED = (401, 403, 404)
# The ownership checks' own answer. Getting it where B's ids reach a later,
# different error shows the foreign id was what got refused.
GUARD_REFUSAL = '{"detail":"Not found"}'
STREAM_SECONDS = 5.0
METHOD_ORDER = ("get", "post", "put", "patch", "delete")

# Parameters that name a resource under another name.
ALIASES = {
    "focus_entity_id": "entity_id",
    "existing_entity_id": "entity_id",
    "source_entity_id": "entity_id",
    "central_entity_id": "entity_id",
    "npc_id": "entity_id",
    "from_id": "entity_id",
    "to_id": "entity_id_2",
    "active_pc_id": "entity_id",
    "location_id": "entity_id",
    "initial_member_ids": "entity_id",
    "player_ids": "entity_id",
    "speaker_character_id": "character_id",
    "selected_character_id": "character_id",
    "controlled_character_ids": "character_id",
    "persona_character_id": "character_id",
    "persona_id": "character_id",
    "scope_character_id": "character_id",
    "actor_id": "entity_id",
    "world_id": "universe_id",
    "mv_id": "multiverse_id",
    "parent_template_id": "template_id",
    "source_fact_ids": "fact_id",
    "ingestion_job_id": "job_id",
    "monitor_session_id": "session_id",
    "snapshot_a_id": "snapshot_id",
    "snapshot_b_id": "snapshot_id",
    "source_document_ids": "source_id",
    "approved_reference_asset_ids": "asset_id",
    "subtable_id": "table_id",
    "authored_prompt_collection_id": "collection_id",
    "tone_profile_ids": "profile_id",
    "lib_id": "library_id",
    "archetype_id": "entity_id",
    # A chat's rules source: loaded as a pack wherever one has this id.
    "system_source_id": "pack_id",
}

COMBAT = "combat sessions are keyed by (universe, client-chosen key); the universe is checked"
STORED = "stored as a label on the caller's own row; nothing loads the row it names"
LINK = "a share link is the permission: whoever holds it may read what it publishes"
PUBLIC = "a published listing is readable and importable by every signed-in user"
# (path, parameter) pairs whose foreign id is accepted, read in the handler and
# found harmless. A LEAK is excused only for PUBLIC and LINK.
REVIEWED = {
    ("/api/marketplace/listings", ""): PUBLIC,
    ("/api/marketplace/listings/{listing_id}", "listing_id"): PUBLIC,
    ("/api/marketplace/listings/{listing_id}/import", "listing_id"): PUBLIC,
    ("/api/share/{token}", "token"): LINK,
    ("/api/random-tables/{table_id}/roll", "actor_id"): "the handler ignores it",
    ("/api/gm/combat/start", "session_id"): COMBAT,
    ("/api/gm/combat/{session_id}/end", "session_id"): COMBAT,
    ("/api/gm/combat/{session_id}/initiative", "session_id"): COMBAT,
    ("/api/gm/combat/{session_id}/next-round", "session_id"): COMBAT,
    ("/api/gm/capture/insights", "session_id"): STORED,
    ("/api/gm/capture/insights", "entry_id"): STORED,
    ("/api/gm/share/publish", "session_id"): STORED,
    ("/api/gm/share/publish", "source_fact_ids"): STORED,
    ("/api/play-sessions", "player_ids"): STORED,
    ("/api/gm/prep/commit", "thread_id"): "overwritten with the id of the thread the handler creates",
    ("/api/prompt-collections", "entry_id"): "names an entry inside the collection being created",
    ("/api/prompt-collections/{collection_id}", "entry_id"): "names an entry inside the caller's own collection",
    ("/api/image/visual-identities/current", "approved_reference_asset_ids"): STORED,
    ("/api/ingest/packs/{pack_id}", "source_document_ids"): "the update model has no such field; it is dropped",
    ("/api/modes/active", "world_id"): "stored in the caller's own mode; nothing loads the world",
    ("/api/image/scene", "session_id"): "sent with conversation_id here; form_probes sends it alone",
    ("/api/universes/universes/{universe_id}/seed", "template_ids"): "the handler ignores it",
    ("/api/chat", "world_id"): "only a fallback for universe_id, and checked when it is used",
}


class Answer(NamedTuple):
    status_code: int
    text: str


def leaks(canary: str, text: str) -> bool:
    """Titles get title-cased and names slugged, so case must not hide a leak."""
    return canary.lower() in text.lower()


def canonical(name: str) -> str:
    if name in ALIASES:
        return ALIASES[name]
    return name[:-1] if name.endswith("_ids") else name


def seed_user(client: Any, user_id: str, text: str, problems: list[str]) -> dict[str, str]:
    """Create one of each ownable resource for a user; returns ids by parameter."""
    ids: dict[str, str] = {"user_id": user_id}

    def post(key: str, path: str, body: Any, *pick: str, params: dict[str, Any] | None = None) -> Any:
        response = client.post(path, json=body, params=params, headers=csrf_headers(client))
        if response.status_code not in (200, 201):
            problems.append(f"{key}: POST {path} -> {response.status_code} {response.text[:200]}")
            return None
        data = response.json()
        for name in pick:
            if isinstance(data, dict) and data.get(name):
                ids[key] = str(data[name])
                break
        else:
            problems.append(f"{key}: no id in {str(data)[:200]}")
        return data

    post("multiverse_id", "/api/universes/multiverses", {"name": text, "description": text}, "id")
    post(
        "universe_id",
        "/api/universes/universes",
        {"name": text, "description": text, "multiverse_id": ids["multiverse_id"]},
        "id",
    )
    uni = ids["universe_id"]
    for key in ("entity_id", "entity_id_2"):
        post(
            key,
            "/api/entities/entities",
            {"universe_id": uni, "name": f"{text} {key}", "entity_type": "character", "description": text},
            "id",
            "entity_id",
        )
    post("character_id", "/api/entities/characters", {"name": text, "description": text}, "id")
    base = f"/api/entities/entities/{uni}"
    post("fact_id", f"{base}/facts", {"statement": text, "entity_ids": [ids["entity_id"]]}, "id", "fact_id")
    post("axiom_id", f"{base}/axioms", {"statement": text, "domain": "metaphysics"}, "id", "axiom_id")
    post(
        "relationship_id",
        "/api/entities/entities/relationships",
        None,
        "id",
        "relationship_id",
        params={"from_id": ids["entity_id"], "to_id": ids["entity_id_2"], "rel_type": "KNOWS"},
    )
    edges = client.get(f"/api/entities/entities/universes/{uni}/relationships").json().get("relationships") or []
    if edges:
        ids["relationship_id"] = str(edges[0]["relationship_id"])
        problems[:] = [p for p in problems if not p.startswith("relationship_id: no id")]
    post("session_id", "/api/chat", {"title": text, "universe_id": uni}, "id", "session_id")
    post("snapshot_id", f"/api/universes/universes/{uni}/snapshots", {"name": text, "description": text}, "id", "snapshot_id")
    post(
        "template_id",
        "/api/templates",
        {"universe_id": uni, "name": text, "description": text, "entity_type": "character"},
        "template_id",
    )
    post("pack_id", "/api/ingest/packs", {"name": text, "description": text}, "id", "pack_id")
    post(
        "table_id",
        "/api/random-tables",
        {"name": text, "universe_id": uni, "dice_formula": "1d20", "entries": [{"min_roll": 1, "max_roll": 20, "value": text}]},
        "table_id",
        "id",
    )
    post(
        "collection_id",
        "/api/prompt-collections",
        {"name": text, "universe_id": uni, "entries": [{"question_text": text}]},
        "collection_id",
        "id",
    )
    post("library_id", "/api/tone/libraries", {"name": text, "universe_id": uni}, "library_id", "id")
    seed_rows(ids, text, problems)
    saved = client.post(
        "/api/ingest/sources/upload",
        files={"file": (f"{text}.txt", text.encode(), "text/plain")},
        data={"universe_id": uni, "ingest_now": "false"},
        headers=csrf_headers(client),
    )
    if saved.status_code == 201:
        ids["source_id"] = str(saved.json()["id"])
    else:
        problems.append(f"source_id: upload -> {saved.status_code} {saved.text[:200]}")
    post("token_id", "/api/auth/tokens", {"name": text}, "id")
    if "story_id" in ids:
        shared = {"universe_id": uni, "story_id": ids["story_id"], "title": text, "content": text}
        share = post("artifact_id", "/api/gm/share/publish", {**shared, "artifact_type": "recap"}, "artifact_id")
        if share:
            ids["token"] = share["token"]
        post("party_id", "/api/parties", {"story_id": ids["story_id"], "name": text}, "id", "party_id")
        post(
            "play_session_id",
            "/api/play-sessions",
            {"story_id": ids["story_id"], "universe_id": uni, "session_number": 1, "gm_notes": text},
            "id",
            "session_id",
        )
        post(
            "thread_id",
            "/api/gm/hooks/save",
            {"universe_id": uni, "story_id": ids["story_id"], "title": text, "description": text},
            "id",
            "thread_id",
        )
    if "character_id" in ids:
        post(
            "listing_id",
            "/api/marketplace/listings",
            {"kind": "character", "source": ids["character_id"], "summary": "public text"},
            "listing_id",
        )
    post(
        "entry_id",
        "/api/lorebook/entries",
        {"content": text, "keywords": ["x"]},
        "id",
        "entry_id",
        params={"character_id": ids.get("character_id")},
    )
    return ids


def seed_rows(ids: dict[str, str], text: str, problems: list[str]) -> None:
    """Rows only a played story (or an ingestion run) creates."""
    from uuid import UUID

    from monitor_data.schemas.base import ProposalType, Speaker
    from monitor_data.schemas.character_sheets import CharacterSheetCreate
    from monitor_data.schemas.generated_assets import AssetType, GeneratedAssetCreate
    from monitor_data.schemas.ingestion_jobs import IngestionJobCreate
    from monitor_data.schemas.memories import MemoryCreate
    from monitor_data.schemas.proposed_changes import ProposedChangeCreate
    from monitor_data.schemas.scenes import SceneCreate, TurnCreate
    from monitor_data.schemas.facts import EventCreate
    from monitor_data.schemas.stories import StoryCreate
    from monitor_data.schemas.transcripts import TranscriptCreate
    from monitor_data.tools.mongodb_tools import character_sheets, generated_assets, ingestion_jobs
    from monitor_data.tools.mongodb_tools import memories, proposals, scenes, transcripts
    from monitor_data.tools.neo4j_tools import facts, stories

    uni, entity = UUID(ids["universe_id"]), UUID(ids["entity_id"])

    def put(key: str, make: Any, attr: str) -> None:
        try:
            ids[key] = str(getattr(make(), attr))
        except Exception as exc:  # noqa: BLE001  # reason: an unseeded row is reported as a gap, not a crash
            problems.append(f"{key}: {type(exc).__name__}: {str(exc)[:200]}")

    put("story_id", lambda: stories.neo4j_create_story(StoryCreate(universe_id=uni, title=text, premise=text)), "id")
    if "story_id" not in ids:
        return
    story = UUID(ids["story_id"])
    put(
        "scene_id",
        lambda: scenes.mongodb_create_scene(
            SceneCreate(story_id=story, universe_id=uni, title=text, purpose=text, participating_entities=[entity])
        ),
        "scene_id",
    )
    scene = UUID(ids["scene_id"])
    # Starting a conversation needs a model, so its transcript is written here.
    from monitor_data.db.mongodb import get_mongodb_client

    db = get_mongodb_client()
    ids["conversation_id"], ids["log_entry_id"] = str(uuid4()), str(uuid4())
    db.get_collection("conversations").insert_one(
        {
            "conversation_id": ids["conversation_id"],
            "universe_id": str(uni),
            "npc_ids": [ids["entity_id"]],
            "client_session": {"character_id": ids.get("character_id")},
            "turns": [{"id": str(uuid4()), "speaker_role": "npc", "text": text}],
        }
    )
    db.get_collection("chat_messages").insert_one(
        {"id": ids["log_entry_id"], "session_id": ids.get("session_id"), "role": "player", "content": text}
    )
    from monitor_data.schemas.visual_identity import VisualIdentityCreate
    from monitor_data.tools.mongodb_tools.visual_identities import mongodb_upsert_visual_identity

    put(
        "identity_id",
        lambda: mongodb_upsert_visual_identity(
            VisualIdentityCreate(character_id=ids.get("character_id"), description=text)
        ),
        "identity_id",
    )
    put(
        "event_id",
        lambda: facts.neo4j_create_event(
            EventCreate(universe_id=uni, title=text, description=text, start_time=datetime(2026, 1, 1, tzinfo=UTC))
        ),
        "id",
    )
    put(
        "transcript_id",
        lambda: transcripts.mongodb_create_transcript(
            TranscriptCreate(universe_id=uni, story_id=story, owner_id=ids["user_id"], text=text)
        ),
        "transcript_id",
    )
    put("turn_id", lambda: scenes.mongodb_append_turn(scene, TurnCreate(speaker=Speaker.GM, text=text)), "turn_id")
    put(
        "proposal_id",
        lambda: proposals.mongodb_create_proposed_change(
            ProposedChangeCreate(
                scene_id=scene, story_id=story, change_type=ProposalType.FACT, content={"statement": text}
            )
        ),
        "proposal_id",
    )
    put(
        "sheet_id",
        lambda: character_sheets.mongodb_create_character_sheet(
            CharacterSheetCreate(entity_id=entity, system_name="x", background=text)
        ),
        "sheet_id",
    )
    put(
        "memory_id",
        lambda: memories.mongodb_create_memory(MemoryCreate(universe_id=uni, entity_id=entity, text=text)),
        "memory_id",
    )
    put(
        "job_id",
        lambda: ingestion_jobs.mongodb_create_ingestion_job(
            IngestionJobCreate(
                universe_id=uni, source_id=uuid4(), doc_id=uuid4(), source_title=text, owner_id=ids["user_id"]
            )
        ),
        "job_id",
    )
    put(
        "asset_id",
        lambda: generated_assets.mongodb_create_generated_asset(
            GeneratedAssetCreate(
                asset_type=AssetType.SCENE,
                minio_key=f"sweep/{uuid4()}",
                byte_size=1,
                prompt=text,
                provider_id="x",
                provider_model="x",
                universe_id=uni,
                story_id=story,
                scene_id=scene,
            )
        ),
        "asset_id",
    )


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


def lookup(ids: dict[str, str], name: str, path: str) -> str | None:
    key = canonical(name)
    # Two resources share the name session_id: chat sessions and play sessions.
    if key == "session_id" and "play-session" in path:
        key = "play_session_id"
    return ids.get(key)


def build_body(schema: Schema, node: Any, name: str, pick: Any, text: str, used: set[str], depth: int = 0) -> Any:
    """A body with every id property the route declares, required or not."""
    node = schema.resolve(node)
    if not isinstance(node, dict) or depth > 4:
        return None
    if name.endswith(("_id", "_ids")):
        value = pick(name)
        if value is None:
            return None
        used.add(name)
        return [value] if name.endswith("_ids") or node.get("type") == "array" else value
    if node.get("enum"):
        return node["enum"][0]
    kind = node.get("type")
    if kind == "object" or "properties" in node:
        required = set(node.get("required", []))
        out: dict[str, Any] = {}
        for prop, sub in node.get("properties", {}).items():
            inner = schema.resolve(sub)
            nested = isinstance(inner, dict) and (
                inner.get("type") == "array" and "properties" in (schema.resolve(inner.get("items", {})) or {})
            )
            if prop in required or prop.endswith(("_id", "_ids")) or prop == "expected_version" or nested:
                value = build_body(schema, sub, prop, pick, text, used, depth + 1)
                if value is not None:
                    out[prop] = value
        return out
    if kind == "array":
        item = build_body(schema, node.get("items", {}), "", pick, text, used, depth + 1)
        return [item] if item else []
    if kind == "integer":
        return max(1, int(node.get("minimum", 1)))
    if kind == "number":
        return float(node.get("minimum", 1))
    if kind == "boolean":
        return False
    if kind == "string":
        if node.get("format") == "date-time":
            return "2026-01-01T00:00:00Z"
        if node.get("format") == "uuid":
            return str(uuid4())
        pattern = node.get("pattern", "")
        if pattern.startswith("^("):
            return pattern[2:].split("|")[0].split(")")[0]
        return text[: node.get("maxLength", 200)]
    return None


def request(
    client: Any, schema: Schema, path: str, method: str, op: dict[str, Any], mine: dict[str, str],
    theirs: dict[str, str], foreign: str | None, text: str,
) -> tuple[Answer, set[str]] | None:
    """Send one request; ``foreign`` is the single parameter that names A's row."""
    import httpx

    used: set[str] = set()

    def pick(name: str) -> str | None:
        return lookup(theirs if name == foreign else mine, name, path)

    for name in PARAM_RE.findall(path):
        if pick(name) is None:
            return None
        used.add(name)
    target = PARAM_RE.sub(lambda m: str(pick(m.group(1))), path)
    params: dict[str, Any] = {}
    for p in op.get("parameters", []):
        if p.get("in") != "query":
            continue
        value = build_body(schema, p.get("schema", {}), p["name"], pick, text, used)
        if value is not None and (p.get("required") or p["name"].endswith(("_id", "_ids"))):
            params[p["name"]] = value
    node = schema.json_body(op)
    body = build_body(schema, node, "", pick, text, used) if node else None
    # Event streams never end, so read what arrives in a few seconds.
    deadline, chunks = time.monotonic() + STREAM_SECONDS, []
    with client.stream(
        method.upper(), target, params=params, json=body, headers=csrf_headers(client)
    ) as response:
        streaming = "event-stream" in response.headers.get("content-type", "")
        try:
            for chunk in response.iter_text():
                chunks.append(chunk)
                if streaming and time.monotonic() > deadline:
                    break
        except httpx.ReadTimeout:
            if not streaming:
                raise
        return Answer(response.status_code, "".join(chunks)), used


def sweep(
    client: Any, schema: Schema, mine: dict[str, str], theirs: dict[str, str], canary: str
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    import httpx

    findings: list[dict[str, Any]] = []
    untested: dict[str, str] = {}
    text = "probe text"
    operations = sorted(schema.operations(), key=lambda o: METHOD_ORDER.index(o[1]))
    for path, method, op in operations:
        route = f"{method.upper()} {path}"
        if path in SKIP_PATHS or "/admin/" in path or path.startswith("/api/llm/"):
            continue
        # A control DELETE would destroy B's seed, so deletes run without one.
        try:
            control = (
                request(client, schema, path, method, op, mine, theirs, None, text)
                if method != "delete"
                else None
            )
        except httpx.HTTPError as exc:
            untested[route] = f"control {type(exc).__name__}"
            continue
        names = control[1] if control else set(PARAM_RE.findall(path))
        control_status = control[0].status_code if control else None
        if control is None and any(lookup(theirs, n, path) is None for n in names):
            untested[route] = "no seeded id for " + ", ".join(
                n for n in PARAM_RE.findall(path) if lookup(theirs, n, path) is None
            )
            continue
        for name in sorted(names):
            key = f"{route} [{name}]"
            if lookup(theirs, name, path) is None:
                untested[key] = "A owns no such id"
                continue
            try:
                probe = request(client, schema, path, method, op, mine, theirs, name, text)
            except httpx.HTTPError as exc:
                untested[key] = type(exc).__name__
                continue
            if probe is None:
                untested[key] = "B owns no id for this path"
                continue
            response = probe[0]
            row = {
                "route": route,
                "foreign": name,
                "status": response.status_code,
                "control": control_status,
                "body": response.text[:300],
            }
            kind = "LEAK" if leaks(canary, response.text) else "NOT-REFUSED"
            reason = REVIEWED.get((path, name))
            if reason and (kind != "LEAK" or reason in (PUBLIC, LINK)):
                continue
            if kind == "LEAK" or response.status_code not in REFUSED:
                findings.append({"kind": kind, **row})
                print(
                    f"{kind}: {key} -> {response.status_code} (control {control_status}) "
                    f"{response.text[:160]!r}",
                    flush=True,
                )
            elif control_status in REFUSED and not (GUARD_REFUSAL in response.text and GUARD_REFUSAL not in control[0].text):
                untested[key] = f"control is refused too ({control_status})"
    return findings, untested


def list_probes(client: Any, schema: Schema, canary: str) -> list[dict[str, Any]]:
    """Call every parameterless GET bare: an unfiltered list must not mix users."""
    findings = []
    for path, method, _op in schema.operations():
        if method != "get" or "{" in path or path in SKIP_PATHS:
            continue
        for query in ({}, {"limit": 100}):
            response = client.get(path, params=query)
            if leaks(canary, response.text) and REVIEWED.get((path, "")) != PUBLIC:
                print(f"LEAK: GET {path} {query} lists another user's rows", flush=True)
                findings.append({"kind": "LEAK", "route": f"GET {path}", "foreign": "(no filter)"})
                break
    return findings


def form_probes(client: Any, mine: dict[str, str], theirs: dict[str, str], canary: str) -> list[dict[str, Any]]:
    """Form routes, and bodies the schema walk cannot isolate, one foreign id each."""
    book = json.dumps({"entries": {"0": {"key": ["x"], "content": "probe text"}}})
    blob = ("probe.txt", b"probe text", "text/plain")
    own_form = {"universe_id": mine["universe_id"]}
    # The guard once stopped reading a body after 500 ids, so a foreign id
    # behind that many of the caller's own went through unchecked.
    padding = {"pad": [{"universe_id": mine["universe_id"]}] * 600}
    cases: list[tuple[str, str, dict[str, Any]]] = [
        ("/api/lorebook/import", "character_id", {"data": {"payload": book}}),
        ("/api/ingest/assets/upload", "universe_id", {"files": {"file": blob}}),
        ("/api/ingest/assets/upload", "source_id", {"files": {"file": blob}, "data": own_form}),
        ("/api/ingest/sources/upload", "multiverse_id", {"files": {"file": blob}}),
        ("/api/ingest/sources/upload", "story_id", {"files": {"file": blob}}),
        ("/api/gm/audio/transcribe", "universe_id", {"files": {"file": blob}}),
        ("/api/gm/audio/transcribe", "story_id", {"files": {"file": blob}, "data": own_form}),
        ("/api/gm/audio/transcribe", "scene_id", {"files": {"file": blob}, "data": own_form}),
        ("/api/gm/audio/transcribe", "session_id", {"files": {"file": blob}, "data": own_form}),
        ("/api/gm/lookup/npc", "universe_id", {"json": {**padding, "query": "probe text"}}),
        ("/api/chat", "system_source_id", {"json": {"title": "probe", "pack_id": mine["pack_id"]}}),
        ("/api/image/scene", "session_id", {"json": {}}),
        ("/api/image/scene", "conversation_id", {"json": {}}),
    ]
    findings = []
    for path, name, kwargs in cases:
        value = lookup(theirs, name, path)
        if value is None:
            findings.append({"kind": "NOT-REFUSED", "route": path, "foreign": name, "body": "A has no such id"})
            continue
        part = "json" if "json" in kwargs else "data"
        sent = {**kwargs, part: {**kwargs.get(part, {}), name: value}}
        response = client.post(path, headers=csrf_headers(client), **sent)
        if not leaks(canary, response.text) and response.status_code in REFUSED:
            print(f"FORM OK: POST {path} [{name}] -> {response.status_code}")
            continue
        kind = "LEAK" if leaks(canary, response.text) else "NOT-REFUSED"
        print(f"{kind}: POST {path} [{name}] -> {response.status_code} {response.text[:160]!r}", flush=True)
        findings.append(
            {"kind": kind, "route": f"POST {path}", "foreign": name, "status": response.status_code, "body": response.text[:300]}
        )
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--admin-login", required=True)
    parser.add_argument("--admin-password", required=True)
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--report", default=None, help="Write findings as JSON here")
    args = parser.parse_args(argv)

    import httpx

    base = args.base_url.rstrip("/")
    ctx = SmokeContext(
        make_client=lambda: httpx.Client(base_url=base, timeout=180.0),
        admin_login=args.admin_login,
        admin_password=args.admin_password,
    )
    users, report = new_state(), Report()
    stage_admin_login(ctx, users, report)
    stage_invites_signup(ctx, users, report)
    if not report.ok:
        print("SETUP FAILED: " + "; ".join(report.failures), flush=True)
        return 2
    schema = Schema(users.admin.get("/openapi.json").json())
    canary = f"cnry{secrets.token_hex(6)}"
    problems: list[str] = []
    theirs = seed_user(users.client_a, users.user_a_id, f"SECRET {canary}", problems)
    mine = seed_user(users.client_b, users.user_b_id, "b own text", problems)
    for problem in problems:
        print(f"SEED GAP: {problem}", flush=True)
    users.client_b.timeout = args.timeout
    findings = list_probes(users.client_b, schema, canary)
    findings += form_probes(users.client_b, mine, theirs, canary)
    swept, untested = sweep(users.client_b, schema, mine, theirs, canary)
    findings += swept
    for key, why in sorted(untested.items()):
        print(f"UNTESTED: {key}: {why}")
    leaks = sum(f["kind"] == "LEAK" for f in findings)
    print(
        f"MIXED RESULT: {leaks} leak(s), {len(findings) - leaks} not refused, "
        f"{len(untested)} untested, {len(problems)} seed gap(s)",
        flush=True,
    )
    if args.report:
        Path(args.report).write_text(
            json.dumps({"findings": findings, "untested": untested, "seed_gaps": problems}, indent=2),
            encoding="utf-8",
        )
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
