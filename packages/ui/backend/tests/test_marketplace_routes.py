"""MP-10/MP-11: marketplace routes across two real (cookie-authenticated) users.

Hermetic: FakePostgres for identity and one mongomock database shared by the
characters, character-template, lorebook and marketplace code paths.
"""

from __future__ import annotations

import json
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

import monitor_data.db.mongodb as mongodb_module
import monitor_data.tools.mongodb_tools.character_templates as templates_mod
import monitor_data.tools.mongodb_tools.lorebook_tools as lorebook_mod
import monitor_data.tools.mongodb_tools.marketplace as market_mod
import monitor_data.tools.mongodb_tools.templates as entity_templates_mod
import monitor_ui.ownership as ownership_mod
from fake_postgres import FakePostgres
from monitor_data.db.mongodb import MongoDBClient
from monitor_ui.auth import get_postgres
from monitor_ui.config import get_settings
from monitor_ui.main import app


@pytest.fixture
def fake_db() -> FakePostgres:
    return FakePostgres()


@pytest.fixture
def mongo(monkeypatch: pytest.MonkeyPatch) -> MongoDBClient:
    import mongomock

    client = mongomock.MongoClient()
    holder = MongoDBClient()
    holder._client = client
    holder._db = client["monitor"]
    holder._indexes_created = True
    for module in (mongodb_module, templates_mod, entity_templates_mod, lorebook_mod, market_mod):
        monkeypatch.setattr(module, "get_mongodb_client", lambda: holder)
    monkeypatch.setattr(ownership_mod, "_characters_collection", lambda: holder.get_collection("characters"))
    # A foreign card id falls back to the Neo4j entity lookup: no entities here.
    monkeypatch.setattr(ownership_mod, "_universes_of_entities", lambda ids: {})
    return holder


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, fake_db: FakePostgres, mongo: MongoDBClient):
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    import monitor_ui.auth as auth_mod

    monkeypatch.setattr(auth_mod, "_signup_limiter", None)
    monkeypatch.setattr(auth_mod, "_login_limiter", None)
    get_settings.cache_clear()

    async def _fake_get_postgres() -> FakePostgres:
        return fake_db

    app.dependency_overrides[get_postgres] = _fake_get_postgres
    yield TestClient(app)
    app.dependency_overrides.pop(get_postgres, None)
    get_settings.cache_clear()


def _csrf(c: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": c.cookies.get("monitor_csrf", "")}


def _signup(c: TestClient, username: str) -> dict:
    if not c.cookies.get("monitor_csrf"):
        c.get("/api/auth/config")
    r = c.post(
        "/api/auth/signup",
        json={"email": f"{username}@example.com", "username": username, "password": "correct horse battery"},
        headers=_csrf(c),
    )
    assert r.status_code == 201, r.text
    return r.json()


def _post(c: TestClient, path: str, body: dict | None = None):  # type: ignore[no-untyped-def]
    return c.post(path, json=body or {}, headers=_csrf(c))


@pytest.fixture
def alice(client: TestClient) -> TestClient:
    _signup(client, "alice")
    return client


@pytest.fixture
def bob(alice: TestClient) -> TestClient:
    other = TestClient(app)
    _signup(other, "bob")
    return other


def _alice_character(c: TestClient) -> dict:
    r = _post(
        c,
        "/api/entities/characters",
        {
            "name": "Mira",
            "description": "An innkeeper.",
            "personality": "Warm.",
            "first_message": "Welcome!",
            "gm_notes": "SECRET: she is the spy",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def _alice_template(c: TestClient) -> dict:
    r = _post(
        c,
        "/api/characters/templates",
        {"name": "Varys", "concept": "spymaster", "backstory_beats": ["born poor"], "gm_notes": "SECRET"},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _publish(c: TestClient, kind: str, source: str, **extra) -> dict:  # type: ignore[no-untyped-def]
    r = _post(c, "/api/marketplace/listings", {"kind": kind, "source": source, **extra})
    assert r.status_code == 201, r.text
    return r.json()


def _user_id(fake_db: FakePostgres, username: str) -> str:
    return next(str(uid) for uid, row in fake_db.users.items() if row["username"] == username)


class TestPublishAndImport:
    def test_unauthenticated_denied(self, client: TestClient) -> None:
        assert client.get("/api/marketplace/listings").status_code == 401
        assert client.get(f"/api/marketplace/listings/{uuid4()}").status_code == 401

    def test_character_round_trip_between_users(self, alice: TestClient, bob: TestClient, mongo, fake_db) -> None:
        character = _alice_character(alice)
        listing = _publish(alice, "character", character["id"], summary="Runs the inn", tags=["Inn"])

        assert listing["is_mine"] is True
        assert listing["publisher_name"] == "alice"
        assert listing["title"] == "Mira"
        assert "owner_id" not in listing and "source_ref" not in listing

        browse = bob.get("/api/marketplace/listings").json()
        assert [item["listing_id"] for item in browse["listings"]] == [listing["listing_id"]]
        assert browse["listings"][0]["is_mine"] is False

        detail = bob.get(f"/api/marketplace/listings/{listing['listing_id']}")
        assert detail.status_code == 200
        blob = json.dumps(detail.json())
        assert "SECRET" not in blob
        assert _user_id(fake_db, "alice") not in blob
        assert character["id"] not in blob

        imported = _post(bob, f"/api/marketplace/listings/{listing['listing_id']}/import")
        assert imported.status_code == 201, imported.text
        copy_id = imported.json()["created_id"]
        assert copy_id != character["id"]

        bob_chars = {c["id"] for c in bob.get("/api/entities/characters").json()}
        assert copy_id in bob_chars
        copy_doc = mongo.get_collection("characters").find_one({"id": copy_id})
        assert copy_doc["owner_id"] == _user_id(fake_db, "bob")
        assert copy_doc["name"] == "Mira"
        assert "SECRET" not in (copy_doc.get("gm_notes") or "")

        # Alice cannot see Bob's copy; Bob still cannot reach Alice's source.
        assert alice.get(f"/api/entities/characters/{copy_id}").status_code == 404
        assert bob.get(f"/api/entities/characters/{character['id']}").status_code == 404

        after = alice.get(f"/api/marketplace/listings/{listing['listing_id']}").json()
        assert after["import_count"] == 1

    def test_template_round_trip_and_source_independence(self, alice: TestClient, bob: TestClient) -> None:
        template = _alice_template(alice)
        listing = _publish(alice, "character_template", template["template_id"])

        imported = _post(bob, f"/api/marketplace/listings/{listing['listing_id']}/import").json()
        copy = bob.get(f"/api/characters/templates/{imported['created_id']}").json()
        assert copy["name"] == "Varys"
        assert copy["backstory_beats"] == ["born poor"]
        assert copy["gm_notes"] == ""

        # Deleting the source leaves the listing and Bob's copy intact.
        r = alice.delete(f"/api/characters/templates/{template['template_id']}", headers=_csrf(alice))
        assert r.status_code == 204
        assert bob.get(f"/api/marketplace/listings/{listing['listing_id']}").status_code == 200
        assert bob.get(f"/api/characters/templates/{imported['created_id']}").status_code == 200
        # ...but the listing can no longer be republished from it.
        assert _post(alice, f"/api/marketplace/listings/{listing['listing_id']}/republish").status_code == 409

    def test_cannot_publish_someone_elses_source(self, alice: TestClient, bob: TestClient) -> None:
        character = _alice_character(alice)
        template = _alice_template(alice)

        for kind, source in (("character", character["id"]), ("character_template", template["template_id"])):
            r = _post(bob, "/api/marketplace/listings", {"kind": kind, "source": source})
            assert r.status_code == 404, (kind, r.text)

    def test_cannot_publish_a_template_as_a_character(self, alice: TestClient) -> None:
        template = _alice_template(alice)
        r = _post(alice, "/api/marketplace/listings", {"kind": "character", "source": template["template_id"]})
        assert r.status_code == 404

    def test_unknown_world_is_not_found(self, alice: TestClient) -> None:
        r = _post(alice, "/api/marketplace/listings", {"kind": "world", "source": str(uuid4())})
        assert r.status_code == 404


class TestListingControl:
    def test_only_the_publisher_edits_republishes_or_unlists(self, alice: TestClient, bob: TestClient) -> None:
        listing = _publish(alice, "character", _alice_character(alice)["id"])
        lid = listing["listing_id"]

        assert bob.patch(f"/api/marketplace/listings/{lid}", json={"title": "x"}, headers=_csrf(bob)).status_code == 403
        assert _post(bob, f"/api/marketplace/listings/{lid}/republish").status_code == 403
        assert _post(bob, f"/api/marketplace/listings/{lid}/unlist").status_code == 403

        r = alice.patch(f"/api/marketplace/listings/{lid}", json={"title": "Mira of the Goose"}, headers=_csrf(alice))
        assert r.status_code == 200 and r.json()["title"] == "Mira of the Goose"
        assert _post(alice, f"/api/marketplace/listings/{lid}/republish").status_code == 200

    def test_unlisted_listing_is_hidden_from_others(self, alice: TestClient, bob: TestClient) -> None:
        lid = _publish(alice, "character", _alice_character(alice)["id"])["listing_id"]
        assert _post(alice, f"/api/marketplace/listings/{lid}/unlist").status_code == 200

        assert bob.get("/api/marketplace/listings").json()["total"] == 0
        for method, path in (
            ("GET", f"/api/marketplace/listings/{lid}"),
            ("POST", f"/api/marketplace/listings/{lid}/import"),
        ):
            r = bob.request(method, path, headers=_csrf(bob))
            assert r.status_code == 404 and r.json() == {"detail": "Not found"}, (method, path)
        missing = bob.get(f"/api/marketplace/listings/{uuid4()}")
        assert missing.status_code == 404 and missing.json() == {"detail": "Not found"}

        mine = alice.get("/api/marketplace/listings", params={"mine": "true"}).json()
        assert [item["status"] for item in mine["listings"]] == ["unlisted"]
        assert _post(alice, f"/api/marketplace/listings/{lid}/relist").status_code == 200
        assert bob.get("/api/marketplace/listings").json()["total"] == 1

    def test_admin_removal(self, alice: TestClient, bob: TestClient, fake_db: FakePostgres) -> None:
        lid = _publish(alice, "character", _alice_character(alice)["id"])["listing_id"]

        assert _post(bob, f"/api/marketplace/listings/{lid}/remove").status_code == 403

        fake_db.users[UUID(_user_id(fake_db, "bob"))]["is_admin"] = True
        removed = _post(bob, f"/api/marketplace/listings/{lid}/remove")
        assert removed.status_code == 200 and removed.json()["status"] == "removed"

        # Gone for the publisher too, who cannot relist it.
        assert alice.get(f"/api/marketplace/listings/{lid}").status_code == 404
        assert _post(alice, f"/api/marketplace/listings/{lid}/relist").status_code == 404
        assert alice.get("/api/marketplace/listings", params={"mine": "true"}).json()["total"] == 0

        assert _post(bob, f"/api/marketplace/listings/{lid}/restore").json()["status"] == "published"
        assert alice.get(f"/api/marketplace/listings/{lid}").status_code == 200

    def test_browse_filters(self, alice: TestClient, bob: TestClient) -> None:
        _publish(alice, "character", _alice_character(alice)["id"], tags=["inn"])
        _publish(alice, "character_template", _alice_template(alice)["template_id"])

        def total(**params: str) -> int:
            return int(bob.get("/api/marketplace/listings", params=params).json()["total"])

        assert total() == 2
        assert total(kind="character_template") == 1
        assert total(tag="inn") == 1
        assert total(q="vary") == 1


# ---------------------------------------------------------------------------
# Worlds (M2)
# ---------------------------------------------------------------------------

WORLD_ENTITY = str(uuid4())


def _world_export(*, sourced: bool = False) -> dict:
    return {
        "universe": {"name": "Ashfall", "description": "Embers", "genre": "fantasy"},
        "entities": [{"id": WORLD_ENTITY, "name": "Mira", "entity_type": "character", "is_archetype": False}],
        "facts": [{"statement": "Mira runs the inn.", "entity_ids": [WORLD_ENTITY], "canon_level": "canon"}],
        "axioms": [{"statement": "Fire never dies.", "domain": "physics"}],
        "relationships": [],
        "has_source_provenance": sourced,
    }


@pytest.fixture
def world_env(monkeypatch: pytest.MonkeyPatch, fake_db: FakePostgres):  # type: ignore[no-untyped-def]
    """Patch the Neo4j side: export, setting creation and the CanonKeeper import."""
    import monitor_data.tools.neo4j_tools.world_export as export_mod
    import monitor_ui.routers.marketplace as marketplace_router
    from monitor_agents.canonkeeper.agent import CanonKeeper

    state: dict = {"export": _world_export(), "exported": [], "imports": [], "settings": []}

    def fake_export(universe_id):  # type: ignore[no-untyped-def]
        state["exported"].append(str(universe_id))
        return state["export"]

    def fake_create_setting(universe, name):  # type: ignore[no-untyped-def]
        state["settings"].append({"universe": universe, "name": name})
        return uuid4(), uuid4()

    async def fake_import(self, payload, *, universe_id, listing_id):  # type: ignore[no-untyped-def]
        state["imports"].append({"payload": payload, "universe_id": str(universe_id), "listing_id": listing_id})
        return {"counts": {"entities": 1, "facts": 1, "axioms": 1, "relationships": 0}, "errors": [], "error_count": 0}

    monkeypatch.setattr(export_mod, "neo4j_export_world_canon", fake_export)
    monkeypatch.setattr(marketplace_router, "_create_imported_setting", fake_create_setting)
    monkeypatch.setattr(CanonKeeper, "import_world_payload", fake_import)
    return state


async def _own_world(fake_db: FakePostgres, username: str, *, kind: str = "world") -> str:
    world_id = str(uuid4())
    await fake_db.world_upsert(
        {
            "id": world_id,
            "owner_id": UUID(_user_id(fake_db, username)),
            "label": "Ashfall",
            "active": True,
            "kind": kind,
        }
    )
    return world_id


class TestWorldListings:
    async def test_world_round_trip(self, alice: TestClient, bob: TestClient, fake_db, world_env) -> None:
        world_id = await _own_world(fake_db, "alice")
        listing = _publish(alice, "world", world_id, summary="A grim city")

        assert listing["title"] == "Ashfall"
        assert listing["counts"] == {"entities": 1, "facts": 1, "axioms": 1, "relationships": 0}
        assert listing["contains_ingested"] is False
        assert world_env["exported"] == [world_id]
        assert WORLD_ENTITY not in json.dumps(listing) and world_id not in json.dumps(listing)

        imported = _post(bob, f"/api/marketplace/listings/{listing['listing_id']}/import")
        assert imported.status_code == 201, imported.text
        body = imported.json()
        assert body["kind"] == "world" and body["name"] == "Ashfall" and body["error_count"] == 0

        # The new world is registered to Bob, and the import ran into it.
        new_world = fake_db.worlds[body["created_id"]]
        assert str(new_world["owner_id"]) == _user_id(fake_db, "bob")
        assert world_env["imports"][0]["universe_id"] == body["created_id"]
        assert world_env["imports"][0]["listing_id"] == listing["listing_id"]
        # The new world keeps the listing's metadata.
        assert world_env["settings"][0]["universe"]["genre"] == "fantasy"
        assert world_env["settings"][0]["name"] == "Ashfall"
        # Alice cannot reach Bob's copy.
        assert await fake_db.world_get_for_owner(body["created_id"], UUID(_user_id(fake_db, "alice"))) is None

    async def test_cannot_publish_someone_elses_world(
        self, alice: TestClient, bob: TestClient, fake_db, world_env
    ) -> None:
        world_id = await _own_world(fake_db, "alice")
        r = _post(bob, "/api/marketplace/listings", {"kind": "world", "source": world_id})
        assert r.status_code == 404
        assert world_env["exported"] == []

    async def test_conversatory_is_never_publishable(self, alice: TestClient, fake_db, world_env) -> None:
        world_id = await _own_world(fake_db, "alice", kind="conversatory")
        r = _post(alice, "/api/marketplace/listings", {"kind": "world", "source": world_id})
        assert r.status_code == 404

    async def test_ingested_world_needs_attestation(self, alice: TestClient, fake_db, world_env, mongo) -> None:
        world_env["export"] = _world_export(sourced=True)
        world_id = await _own_world(fake_db, "alice")

        refused = _post(alice, "/api/marketplace/listings", {"kind": "world", "source": world_id})
        assert refused.status_code == 422
        assert "right to share" in refused.json()["detail"]

        listing = _publish(alice, "world", world_id, attest=True)
        assert listing["contains_ingested"] is True
        stored = mongo.get_collection("marketplace_listings").find_one({"listing_id": listing["listing_id"]})
        assert stored["attestation"]["by"] == _user_id(fake_db, "alice")

        # Republishing ingested content needs the attestation again.
        lid = listing["listing_id"]
        assert _post(alice, f"/api/marketplace/listings/{lid}/republish").status_code == 422
        assert _post(alice, f"/api/marketplace/listings/{lid}/republish", {"attest": True}).status_code == 200

    async def test_ingestion_history_also_needs_attestation(self, alice: TestClient, fake_db, world_env, mongo) -> None:
        """Not every commit path writes SUPPORTED_BY edges; an ingestion job on the world counts too."""
        world_id = await _own_world(fake_db, "alice")
        mongo.get_collection("ingestion_jobs").insert_one({"universe_id": world_id})

        r = _post(alice, "/api/marketplace/listings", {"kind": "world", "source": world_id})
        assert r.status_code == 422 and "right to share" in r.json()["detail"]

    async def test_oversized_world_is_refused(
        self, alice: TestClient, fake_db, world_env, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import monitor_ui.routers.marketplace as marketplace_router

        monkeypatch.setattr(marketplace_router, "MAX_PAYLOAD_BYTES", 100)
        world_id = await _own_world(fake_db, "alice")
        r = _post(alice, "/api/marketplace/listings", {"kind": "world", "source": world_id})
        assert r.status_code == 422 and "too large" in r.json()["detail"]
