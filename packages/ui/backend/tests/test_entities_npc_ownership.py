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
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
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


class TestGameSystemSharing:
    """A system is its owner's; admins publish their own to a common pool (DL-20)."""

    @pytest.fixture
    def rules(self, env, monkeypatch):
        import mongomock

        from monitor_data.tools.mongodb_tools import documents, game_systems

        db = mongomock.MongoClient()["monitor"]
        mongo = MagicMock()
        mongo.get_collection.side_effect = lambda name: db[name]
        mongo.__getitem__.side_effect = lambda name: db[name]
        for target in (documents, game_systems):
            monkeypatch.setattr(target, "get_mongodb_client", lambda: mongo)
        monkeypatch.setattr("monitor_data.db.mongodb.get_mongodb_client", lambda: mongo)
        return db

    @staticmethod
    def _add(db, owner: str, **extra: Any) -> str:
        sid = str(uuid4())
        mechanic = {"type": "d20", "formula": "1d20", "success_type": "meet_or_beat"}
        db["game_systems"].insert_one(
            {
                "system_id": sid,
                "name": "House Rules",
                "description": "d",
                "core_mechanic": mechanic,
                "is_builtin": False,
                "owner_id": owner,
                "created_at": datetime.now(UTC),
                **extra,
            }
        )
        return sid

    @staticmethod
    def _user(db: FakePostgres, name: str, *, admin: bool = False) -> tuple[TestClient, str]:
        c = TestClient(app)
        uid = _signup(c, name)["id"]
        db.users[UUID(uid)]["is_admin"] = admin
        return c, uid

    def _visibility(self, c: TestClient, sid: str, public: bool, query: str = "") -> int:
        url = f"/api/entities/systems/{sid}/visibility{query}"
        return c.put(url, json={"is_public": public}, headers=_csrf(c)).status_code

    @pytest.mark.parametrize("admin", [False, True])
    @pytest.mark.parametrize("base", ["/api/systems", "/api/entities/systems"])
    def test_anothers_private_system_does_not_exist_for_anyone(self, env, rules, base, admin):
        """Admins included: being one does not open other people's systems."""
        _, pg, _ = env
        _, maya = self._user(pg, "maya", admin=True)
        theo, _ = self._user(pg, "theo", admin=admin)
        url = f"{base}/{self._add(rules, maya)}"
        if base == "/api/systems":
            assert theo.get(url).status_code == 404
        assert theo.put(url, json={"name": "x"}, headers=_csrf(theo)).status_code == 404
        assert theo.delete(url, headers=_csrf(theo)).status_code == 404
        assert rules["game_systems"].count_documents({"name": "House Rules", "is_builtin": False}) == 1

    def test_a_user_edits_and_deletes_their_own_but_cannot_publish_it(self, env, rules):
        _, pg, _ = env
        maya, uid = self._user(pg, "maya")
        sid = self._add(rules, uid)
        r = maya.put(f"/api/entities/systems/{sid}", json={"name": "Mine"}, headers=_csrf(maya))
        assert (r.status_code, r.json()["name"], r.json()["is_mine"]) == (200, "Mine", True)
        assert self._visibility(maya, sid, True) == 403
        assert maya.delete(f"/api/entities/systems/{sid}", headers=_csrf(maya)).status_code == 204

    def test_an_admin_publishes_their_own_only(self, env, rules):
        _, pg, _ = env
        maya, maya_id = self._user(pg, "maya", admin=True)
        theo, theo_id = self._user(pg, "theo")
        sid, theos = self._add(rules, maya_id), self._add(rules, theo_id)
        assert self._visibility(maya, theos, True) == 404
        assert theo.get(f"/api/systems/{sid}").status_code == 404
        assert self._visibility(maya, sid, True) == 200
        seen = theo.get(f"/api/systems/{sid}").json()
        assert (seen["is_public"], seen["is_mine"]) == (True, False)
        assert maya_id not in str(seen)
        assert theo.delete(f"/api/systems/{sid}", headers=_csrf(theo)).status_code == 404

    def test_any_admin_withdraws_and_is_told_who_it_affects(self, env, rules):
        _, pg, _ = env
        _, maya_id = self._user(pg, "maya", admin=True)
        theo, theo_id = self._user(pg, "theo")
        zoe, _ = self._user(pg, "zoe", admin=True)
        sid = self._add(rules, maya_id, is_public=True)
        rules["chat_sessions"].insert_one({"system_id": sid, "owner_id": theo_id})
        assert self._visibility(zoe, sid, False) == 409
        assert theo.get(f"/api/systems/{sid}").status_code == 200
        assert self._visibility(zoe, sid, False, "?force=true") == 200
        assert theo.get(f"/api/systems/{sid}").status_code == 404

    def test_an_owner_who_is_no_longer_admin_cannot_change_the_pool(self, env, rules):
        _, pg, _ = env
        maya, uid = self._user(pg, "maya")
        sid = self._add(rules, uid, is_public=True)
        assert maya.put(f"/api/systems/{sid}", json={"name": "x"}, headers=_csrf(maya)).status_code == 403
        assert maya.delete(f"/api/systems/{sid}", headers=_csrf(maya)).status_code == 403

    def test_hand_authoring_stays_with_admins(self, env, rules):
        _, pg, _ = env
        maya, _ = self._user(pg, "maya")
        assert maya.post("/api/entities/systems", json={"name": "x"}, headers=_csrf(maya)).status_code == 403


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


def test_padding_a_body_cannot_hide_a_foreign_id():
    """The walk stopped at 500 ids and at depth 5, and let the rest through unchecked."""
    from fastapi import HTTPException

    from monitor_ui.ownership import _BODY_MAX_IDS, _collect_body_ids

    own, foreign = str(uuid4()), str(uuid4())
    repeated = {"x": [{"universe_id": own}] * (_BODY_MAX_IDS + 1), "universe_id": foreign}
    assert _collect_body_ids(repeated) == {"universe_id": {own, foreign}}

    deep: dict = {"universe_id": foreign}
    for _ in range(2000):
        deep = {"x": [deep]}
    assert _collect_body_ids(deep) == {"universe_id": {foreign}}

    distinct = {"x": [{"universe_id": str(uuid4())} for _ in range(_BODY_MAX_IDS)], "universe_id": foreign}
    with pytest.raises(HTTPException) as refused:
        _collect_body_ids(distinct)
    assert refused.value.status_code == 422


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

        for name in (
            "require_pack_owner",
            "require_proposal_owner",
            "require_playable_character",
            "require_conversation_owner",
            "require_story_owner",
            "require_scene_owner",
            "require_party_owner",
            "require_template_owner",
            "require_entities_owner",
            "require_random_table_id_owner",
            "require_collection_owner",
            "require_ingest_source_owner",
        ):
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

    @pytest.mark.parametrize("key", ["source_id", "source_ids"])
    def test_canon_cannot_cite_another_users_book(self, refused, key):
        c, seen = refused
        source = str(uuid4())
        r = c.post(
            "/api/random-tables", json={"name": "t", key: [source] if key == "source_ids" else source}, headers=_csrf(c)
        )
        assert r.status_code == 404 and seen == [("require_ingest_source_owner", source)]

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

    def test_tables_a_roll_would_follow(self, refused):
        c, seen = refused
        sub = str(uuid4())
        body = {"name": "t", "entries": [{"min": 1, "max": 1, "value": "x", "subtable_id": sub}]}
        assert c.post("/api/random-tables", json=body, headers=_csrf(c)).status_code == 404
        assert seen == [("require_random_table_id_owner", sub)]

    def test_lorebook_import_names_its_character_in_a_form(self, refused, monkeypatch):
        """The guard cannot see a form: anyone could write lore into another
        user's character."""
        import monitor_ui.ownership as own
        from monitor_ui.routers import lorebook

        c, seen = refused
        monkeypatch.setattr(lorebook, "require_playable_character", own.require_playable_character)
        wrote = MagicMock()
        monkeypatch.setattr(lorebook, "mongodb_create_lorebook_entry", wrote)
        monkeypatch.setattr(lorebook, "mongodb_save_scan_config", wrote)
        cid = str(uuid4())
        form = {"character_id": cid, "payload": '{"entries": {}}'}
        assert c.post("/api/lorebook/import", data=form, headers=_csrf(c)).status_code == 404
        assert seen == [("require_playable_character", cid)] and not wrote.called

    def test_a_scene_image_does_not_read_a_foreign_session(self, refused, monkeypatch):
        from monitor_ui.routers import image_gen

        c, _ = refused

        async def deny(principal, session_id):
            raise image_gen.HTTPException(status_code=404, detail="Not found")

        read = MagicMock()
        monkeypatch.setattr(image_gen, "require_chat_session_owner", deny)
        monkeypatch.setattr(image_gen, "db_load_messages", read)
        r = c.post("/api/image/scene", json={"session_id": str(uuid4())}, headers=_csrf(c))
        assert r.status_code == 404 and not read.called

    @pytest.mark.parametrize(
        ("path", "key", "resolver"),
        [
            ("/api/gm/session-prep", "story_id", "require_story_owner"),
            ("/api/gm/contradictions/resolve", "story_id", "require_story_owner"),
            ("/api/gm/hooks/save", "story_id", "require_story_owner"),
            ("/api/gm/session-log/propose", "scene_id", "require_scene_owner"),
            ("/api/gm/lookup/party-knowledge", "party_id", "require_party_owner"),
            ("/api/gm/lookup/party-knowledge", "character_ids", "require_playable_character"),
            ("/api/gm/handouts", "focus_entity_id", "require_entities_owner"),
            ("/api/templates", "parent_template_id", "require_template_owner"),
            ("/api/entities/characters/start", "persona_character_id", "require_playable_character"),
            ("/api/chat", "authored_prompt_collection_id", "require_collection_owner"),
        ],
    )
    def test_ids_that_ride_along_with_an_owned_world(self, refused, path, key, resolver):
        """These handlers checked only universe_id, so a caller could pair their
        own world with another user's story, entity or template (SYS-6; live
        mixed-ownership sweep, 2026-12-12)."""
        import asyncio

        import monitor_ui.ownership as own

        _, seen = refused
        foreign = str(uuid4())
        body = {key: [foreign] if key.endswith("_ids") else foreign}

        class FakeRequest:
            method = "POST"
            headers = {"content-type": "application/json"}

            async def json(self):
                return body

        principal = own.Principal(user_id=uuid4(), is_admin=False, via="session")
        with pytest.raises(own.HTTPException) as refusal:
            asyncio.run(own._guard_body_ids(FakeRequest(), None, principal))
        assert refusal.value.status_code == 404, path
        assert [name for name, _ in seen] == [resolver]
        assert foreign in seen[0][1]

    @pytest.mark.parametrize(
        ("path", "extra"),
        [
            (
                "/api/gm/encounter/check",
                {"foes": [{"name": "Ogre", "entity_id": "ID"}], "party": [{"name": "Ana"}]},
            ),
            (
                "/api/gm/encounter/check",
                {"foes": [{"name": "Ogre"}], "party": [{"name": "Ana", "character_id": "ID"}]},
            ),
            (
                "/api/gm/combat/start",
                {"session_id": "s", "combatants": [{"name": "Ogre", "hp": 1, "max_hp": 1, "entity_id": "ID"}]},
            ),
        ],
    )
    def test_entities_linked_inside_an_encounter(self, refused, monkeypatch, path, extra):
        """The guard leaves nested entity ids alone (ad-hoc combatants), so the
        handlers check the ones that do name an entity."""
        import json

        import monitor_ui.ownership as own
        import monitor_ui.routers.gm_tools as gm

        async def allow(*_args):
            return None

        c, seen = refused
        monkeypatch.setattr(own, "require_universe_owner", allow)
        monkeypatch.setattr(gm, "require_universe_owner", allow)
        monkeypatch.setattr(gm, "require_entities_owner", own.require_entities_owner)
        monkeypatch.setattr(gm, "require_playable_character", own.require_playable_character)
        foreign = str(uuid4())
        body = json.loads(json.dumps({"universe_id": str(uuid4()), **extra}).replace('"ID"', f'"{foreign}"'))
        assert c.post(path, json=body, headers=_csrf(c)).status_code == 404
        assert len(seen) == 1 and foreign in seen[0][1]

    def test_nested_entity_reference_in_a_prep_bundle(self, refused):
        from monitor_ui.ownership import _collect_body_ids

        foreign = str(uuid4())
        assert _collect_body_ids({"npcs": [{"existing_entity_id": foreign}]}) == {"existing_entity_id": {foreign}}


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
