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
