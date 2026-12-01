"""Cross-tenant checks for the Entities tab (/api/entities/npcs) and its
neighbours, found in the 2026-12-01 usability test.

A brand-new user's Entities tab listed 26 entities from other users' worlds,
and the detail drawer and profile editor opened them. These tests run the
real router + guard against an in-memory Neo4j that actually applies the
Cypher's universe filters, so an unscoped query returns foreign rows here
exactly as it did live.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

import monitor_data.db.neo4j as neo_mod
from monitor_ui.auth import get_postgres
from monitor_ui.config import get_settings
from monitor_ui.main import app
from fake_postgres import FakePostgres


class FakeNeo:
    """Entities keyed by id; honours the filters the routes put in Cypher."""

    def __init__(self) -> None:
        self.entities: dict[str, dict[str, Any]] = {}
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def add(self, universe_id: str, name: str, **extra: Any) -> str:
        eid = str(uuid4())
        self.entities[eid] = {
            "id": eid,
            "name": name,
            "universe_id": universe_id,
            "entity_type": "character",
            **extra,
        }
        return eid

    def _matching(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        rows = list(self.entities.values())
        if "universe_id" in params:
            rows = [e for e in rows if e["universe_id"] == params["universe_id"]]
        if "owned_universe_ids" in params:
            rows = [e for e in rows if e["universe_id"] in params["owned_universe_ids"]]
        return sorted(rows, key=lambda e: e["name"])

    def execute_read(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append((query, params))
        if "e.id IN $ids" in query:  # ownership._universes_of_entities
            return [{"id": i, "uid": self.entities[i]["universe_id"]} for i in params["ids"] if i in self.entities]
        if "{id: $id}" in query and "Entity" in query:  # get_npc
            e = self.entities.get(params["id"])
            return [{"e": e}] if e else []
        if "count(e) AS total" in query:
            return [{"total": len(self._matching(params))}]
        if "RETURN e ORDER BY" in query:
            rows = self._matching(params)[params["offset"] : params["offset"] + params["limit"]]
            return [{"e": e} for e in rows]
        return []


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    import monitor_ui.auth as _auth_mod

    monkeypatch.setattr(_auth_mod, "_signup_limiter", None)
    monkeypatch.setattr(_auth_mod, "_login_limiter", None)
    get_settings.cache_clear()
    db = FakePostgres()

    async def _fake_get_postgres() -> FakePostgres:
        return db

    app.dependency_overrides[get_postgres] = _fake_get_postgres
    neo = FakeNeo()
    monkeypatch.setattr(neo_mod, "get_neo4j_client", lambda: neo)
    yield TestClient(app), db, neo
    app.dependency_overrides.pop(get_postgres, None)
    get_settings.cache_clear()


def _signup(c: TestClient, name: str) -> dict:
    if not c.cookies.get("monitor_csrf"):
        c.get("/api/auth/config")
    r = c.post(
        "/api/auth/signup",
        json={"email": f"{name}@example.com", "username": name, "password": "correct horse battery"},
        headers=_csrf(c),
    )
    assert r.status_code == 201, r.text
    return r.json()


def _csrf(c: TestClient) -> dict[str, str]:
    return {"X-CSRF-Token": c.cookies.get("monitor_csrf", "")}


def _world(db: FakePostgres, owner_id: str) -> str:
    wid = str(uuid4())
    asyncio.run(
        db.world_upsert(
            {
                "id": wid,
                "owner_id": UUID(owner_id),
                "multiverse_id": str(uuid4()),
                "label": "w",
                "active": True,
            }
        )
    )
    return wid


@pytest.fixture
def two_worlds(env):
    """Theo's world holds a secret NPC; the session belongs to Maya."""
    c, db, neo = env
    theo = _signup(c, "theo")
    theirs = _world(db, theo["id"])
    secret = neo.add(theirs, "Spy", properties='{"want": "betray the queen"}')
    maya = _signup(c, "maya")  # the client's session is now Maya's
    mine = _world(db, maya["id"])
    own = neo.add(mine, "Innkeeper")
    return c, neo, {"mine": mine, "theirs": theirs, "own": own, "secret": secret}


def _names(resp) -> list[str]:
    assert resp.status_code == 200, resp.text
    return [i["name"] for i in resp.json()["items"]]


class TestNpcList:
    def test_list_without_universe_shows_only_own_entities(self, two_worlds):
        c, _, w = two_worlds
        r = c.get("/api/entities/npcs")
        assert _names(r) == ["Innkeeper"]
        assert r.json()["total"] == 1

    def test_list_with_foreign_universe_is_the_generic_404(self, two_worlds):
        c, _, w = two_worlds
        r = c.get("/api/entities/npcs", params={"universe_id": w["theirs"]})
        assert r.status_code == 404 and r.json() == {"detail": "Not found"}
        assert _names(c.get("/api/entities/npcs", params={"universe_id": w["mine"]})) == ["Innkeeper"]

    def test_user_with_no_worlds_gets_nothing_and_no_query(self, env):
        c, db, neo = env
        other = _signup(c, "theo")
        neo.add(_world(db, other["id"]), "Spy")
        _signup(c, "newbie")
        neo.queries.clear()
        assert _names(c.get("/api/entities/npcs")) == []
        assert neo.queries == []  # an empty scope never falls back to an unscoped query


class TestNpcById:
    def test_foreign_npc_detail_is_the_same_404_as_missing(self, two_worlds):
        c, _, w = two_worlds
        foreign = c.get(f"/api/entities/npcs/{w['secret']}")
        missing = c.get(f"/api/entities/npcs/{uuid4()}")
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json() == {"detail": "Not found"}
        assert "betray" not in foreign.text
        assert c.get(f"/api/entities/npcs/{w['own']}").json()["name"] == "Innkeeper"

    def test_foreign_npc_profile_cannot_be_read_or_written(self, two_worlds, monkeypatch):
        c, _, w = two_worlds
        import monitor_data.tools.mongodb_tools as mt

        writes: list[Any] = []
        monkeypatch.setattr(mt, "mongodb_update_npc_profile", lambda *a, **k: writes.append(a))
        monkeypatch.setattr(mt, "mongodb_get_npc_profile", lambda *a, **k: pytest.fail("profile read reached"))

        assert c.get(f"/api/entities/npcs/{w['secret']}/profile").status_code == 404
        r = c.put(f"/api/entities/npcs/{w['secret']}/profile", json={}, headers=_csrf(c))
        assert r.status_code == 404
        assert writes == []


class TestArchetypeLink:
    def test_cannot_link_own_entity_to_foreign_archetype(self, two_worlds, monkeypatch):
        c, neo, w = two_worlds
        import monitor_data.tools.neo4j_tools.entities as ent_tools

        links: list[Any] = []
        monkeypatch.setattr(ent_tools, "neo4j_link_to_archetype", lambda **k: links.append(k) or {"ok": True})
        foreign_arch = neo.add(w["theirs"], "Human", is_archetype=True)
        own_arch = neo.add(w["mine"], "Elf", is_archetype=True)

        r = c.post(f"/api/entities/entities/{w['own']}/link-archetype/{foreign_arch}", headers=_csrf(c))
        assert r.status_code == 404
        assert links == []
        r = c.post(f"/api/entities/entities/{w['own']}/link-archetype/{own_arch}", headers=_csrf(c))
        assert r.status_code == 200, r.text
        assert len(links) == 1


class TestSharedGameSystems:
    """Game systems are shared and ownerless; /api/entities/systems must gate
    writes like /api/systems does, or any user can edit everyone's system."""

    def test_non_admin_cannot_create_edit_or_delete(self, env, monkeypatch):
        c, _, _ = env
        import monitor_ui.routers.entities as entities_mod

        monkeypatch.setattr(entities_mod, "mongodb_update_game_system", lambda *a: pytest.fail("update reached"))
        monkeypatch.setattr(entities_mod, "mongodb_delete_game_system", lambda *a: pytest.fail("delete reached"))
        monkeypatch.setattr(entities_mod, "mongodb_create_game_system", lambda *a: pytest.fail("create reached"))
        _signup(c, "maya")
        sid = str(uuid4())
        assert c.put(f"/api/entities/systems/{sid}", json={"name": "x"}, headers=_csrf(c)).status_code == 403
        assert c.delete(f"/api/entities/systems/{sid}", headers=_csrf(c)).status_code == 403
        assert c.post("/api/entities/systems", json={"name": "x"}, headers=_csrf(c)).status_code == 403


class TestForeignWritesInJsonBodies:
    """The path/query guard cannot see a JSON body, so a POST naming someone
    else's universe_id used to pass it: Theo could create entities in Maya's
    world. Each body shape below carries a foreign id and must 404 before any
    write reaches the data layer."""

    @pytest.fixture
    def writes(self, monkeypatch):
        import monitor_data.tools.neo4j_tools.entities as ent_tools

        calls: list[tuple[str, Any]] = []

        def record(name):
            def fn(*a, **k):
                calls.append((name, a or k))
                payload = {"id": str(uuid4()), "created": [], "deleted": [], "updated": []}
                return type("Stub", (dict,), {"model_dump": lambda self, **kw: dict(self), "__getattr__": dict.get})(
                    payload
                )

            return fn

        for name in (
            "neo4j_create_entity",
            "neo4j_batch_create_entities",
            "neo4j_batch_update_entities",
            "neo4j_batch_delete_entities",
            "neo4j_create_relationship",
        ):
            monkeypatch.setattr(ent_tools, name, record(name), raising=False)
        return calls

    def test_single_create_in_a_foreign_universe(self, two_worlds, writes):
        c, _, w = two_worlds
        r = c.post(
            "/api/entities/entities",
            json={"universe_id": w["theirs"], "name": "Intruder", "entity_type": "character"},
            headers=_csrf(c),
        )
        assert r.status_code == 404 and r.json() == {"detail": "Not found"}
        assert writes == []

    def test_single_create_in_own_universe_still_works(self, two_worlds, writes):
        c, _, w = two_worlds
        r = c.post(
            "/api/entities/entities",
            json={"universe_id": w["mine"], "name": "Fine", "entity_type": "character"},
            headers=_csrf(c),
        )
        assert r.status_code != 404, r.text

    def test_batch_create_with_a_foreign_universe_nested_in_the_list(self, two_worlds, writes):
        c, _, w = two_worlds
        mine = {"universe_id": w["mine"], "name": "A", "entity_type": "character"}
        theirs = {"universe_id": w["theirs"], "name": "B", "entity_type": "character"}
        r = c.post(
            "/api/entities/entities/batch",
            json={"universe_id": w["mine"], "entities": [mine, theirs]},
            headers=_csrf(c),
        )
        assert r.status_code == 404
        assert writes == []  # all-or-nothing: the own item was not written either

    def test_batch_update_and_delete_of_foreign_entities(self, two_worlds, writes):
        c, _, w = two_worlds
        r = c.patch(
            "/api/entities/entities/batch",
            json={"updates": [{"entity_id": w["own"], "update": {}}, {"entity_id": w["secret"], "update": {}}]},
            headers=_csrf(c),
        )
        assert r.status_code == 404
        r = c.request(
            "DELETE",
            "/api/entities/entities/batch",
            json={"entity_ids": [w["own"], w["secret"]], "force": True},
            headers=_csrf(c),
        )
        assert r.status_code == 404
        assert writes == []

    def test_owner_can_batch_delete_their_own_entities(self, two_worlds, writes):
        """The handler read request.continue_on_error, which the schema never
        declared: every batch delete was a 500, owner or not."""
        c, _, w = two_worlds
        r = c.request(
            "DELETE",
            "/api/entities/entities/batch",
            json={"entity_ids": [w["own"]], "force": True},
            headers=_csrf(c),
        )
        assert r.status_code == 200, r.text
        assert [name for name, _ in writes] == ["neo4j_batch_delete_entities"]

    def test_edge_to_a_foreign_entity(self, two_worlds, writes):
        c, _, w = two_worlds
        r = c.post(
            "/api/entities/entities/edges",
            json={"from_id": w["own"], "to_id": w["secret"], "rel_type": "KNOWS"},
            headers=_csrf(c),
        )
        assert r.status_code == 404
        assert writes == []


def test_collect_body_ids_applies_each_key_at_its_own_depth():
    """World, pack and proposal ids count anywhere; entity/character/conversation
    ids only at the top level (deeper ones can be free-form, e.g. ad-hoc combatants)."""
    from monitor_ui.ownership import _collect_body_ids

    a, b, c, d = (str(uuid4()) for _ in range(4))
    body = {
        "universe_id": a,
        "entity_ids": [c, None, 7, ""],
        "character_id": d,
        "entities": [{"universe_id": b, "entity_id": "ad-hoc-goblin", "character_id": "npc-1"}],
        "actions": [{"proposal_id": c}],
        "note": "universe_id",
    }
    assert _collect_body_ids(body) == {
        "universe_id": {a, b},
        "entity_ids": {c},
        "character_id": {d},
        "proposal_id": {c},
    }
    assert _collect_body_ids("not a dict") == {} and _collect_body_ids(None) == {}


class TestBodyKeysAreWiredToTheirResolvers:
    """Wiring: each body key reaches its ownership resolver, and a refusal is the
    generic 404 before the handler runs (the resolvers themselves are tested in
    their own modules)."""

    @pytest.fixture
    def refused(self, env, monkeypatch):
        import monitor_ui.ownership as own

        c, db, neo = env
        _signup(c, "maya")
        seen: list[tuple[str, str]] = []

        def make(name):
            async def deny(db_, principal, value):
                seen.append((name, str(value)))
                raise own.HTTPException(status_code=404, detail="Not found")

            return deny

        for name in ("require_pack_owner", "require_proposal_owner", "require_playable_character", "require_conversation_owner"):
            monkeypatch.setattr(own, name, make(name))
        return c, seen

    def test_proposal_ids_inside_a_batch(self, refused):
        c, seen = refused
        pid = str(uuid4())
        r = c.post(
            "/api/ingest/proposals/batch",
            json={"actions": [{"proposal_id": pid, "action": "accept"}]},
            headers=_csrf(c),
        )
        assert r.status_code == 404 and seen == [("require_proposal_owner", pid)]

    def test_pack_id_when_generating_an_entity(self, refused):
        c, seen = refused
        pack = str(uuid4())
        r = c.post("/api/entities/generate", json={"pack_id": pack, "kind": "npc"}, headers=_csrf(c))
        assert r.status_code == 404 and seen == [("require_pack_owner", pack)]

    def test_character_and_conversation_ids_for_images(self, refused):
        c, seen = refused
        cid = str(uuid4())
        assert c.post("/api/image/portrait", json={"character_id": cid}, headers=_csrf(c)).status_code == 404
        assert seen[-1] == ("require_playable_character", cid)
        conv = str(uuid4())
        r = c.post("/api/image/scene", json={"conversation_id": conv}, headers=_csrf(c))
        assert r.status_code == 404 and seen[-1] == ("require_conversation_owner", conv)


class TestOperatorAndListSurfaces:
    def test_change_log_is_operator_only(self, env):
        """Entries carry no owner or universe, so a per-user view cannot be
        filtered before pagination; every signed-in user used to read all
        users' canon history."""
        c, _, _ = env
        _signup(c, "maya")
        assert c.get("/api/change-log").status_code == 403

    def test_legacy_kgs_listing_is_owner_scoped(self, env, monkeypatch):
        import monitor_ui.routers.pack_library as pl

        c, _, _ = env
        user = _signup(c, "maya")
        seen: list[Any] = []

        def fake_list(flt):
            seen.append(flt)
            return type("R", (), {"packs": []})()

        monkeypatch.setattr(pl, "mongodb_list_knowledge_packs", fake_list)
        assert c.get("/api/ingest/kgs").status_code == 200
        assert [f.owner_id for f in seen] == [user["id"]]  # never an unscoped listing

    def test_merging_packs_requires_owning_each_one(self, env, monkeypatch):
        import monitor_ui.ownership as own

        c, _, _ = env
        _signup(c, "maya")
        seen: list[str] = []

        async def deny(db_, principal, pack_id):
            seen.append(str(pack_id))
            raise own.HTTPException(status_code=404, detail="Not found")

        monkeypatch.setattr(own, "require_pack_owner", deny)
        a, b = str(uuid4()), str(uuid4())
        r = c.post("/api/ingest/packs/merge", json={"pack_ids": [a, b]}, headers=_csrf(c))
        assert r.status_code == 404
        assert len(seen) == 1 and seen[0] in {a, b}  # stops at the first foreign pack
