"""Usability test 2026-12-01: the graph inspector said "No description." for
a universe that has one, because /api/graph/world never sent it for the
multiverse and universe nodes (only for entities)."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

import monitor_ui.routers.graph as graph_mod
from monitor_ui.main import app

pytestmark = pytest.mark.usefixtures("local_auth_mode")


def test_world_graph_nodes_carry_descriptions(monkeypatch: pytest.MonkeyPatch):
    mv = SimpleNamespace(id=uuid4(), name="Saltmarsh", system_name="Custom", description="A tidal setting")
    uni = SimpleNamespace(
        id=uuid4(),
        multiverse_id=mv.id,
        name="Saltmarsh",
        genre="Mystery",
        canon_level=None,
        description="Smugglers bribe the tide",
    )
    blank = SimpleNamespace(id=uuid4(), name="Bare", system_name=None, description="")
    monkeypatch.setattr(graph_mod, "neo4j_ensure_omniverse", lambda: None)
    monkeypatch.setattr(graph_mod, "neo4j_list_multiverses", lambda ids=None: [mv, blank])
    monkeypatch.setattr(graph_mod, "neo4j_list_universes", lambda f: [uni])
    monkeypatch.setattr(graph_mod, "neo4j_list_entities", lambda f: SimpleNamespace(entities=[]))
    monkeypatch.setattr(graph_mod, "neo4j_list_relationships", lambda f: SimpleNamespace(relationships=[]))

    r = TestClient(app).get("/api/graph/world")

    assert r.status_code == 200, r.text
    assert "error" not in r.json(), r.json()
    by_id = {n["id"]: n["data"] for n in r.json()["nodes"]}
    assert by_id[str(uni.id)]["description"] == "Smugglers bribe the tide"
    assert by_id[str(mv.id)]["description"] == "A tidal setting"


def test_universe_graph_asks_for_the_requested_universe(monkeypatch: pytest.MonkeyPatch):
    """The route built UniverseFilter(id=...) — not a field, so pydantic dropped
    it and the query returned the first universe in the database: the Explorer
    showed another universe's name as the root (in a shared database, possibly
    someone else's). The filter must carry the id, and the root must be that
    universe."""
    from monitor_data.schemas.universe import UniverseFilter

    wanted = SimpleNamespace(id=uuid4(), name="Wanted", genre="Mystery", canon_level=None)
    other = SimpleNamespace(id=uuid4(), name="Somebody Else's", genre="Horror", canon_level=None)

    def fake_list_universes(f: UniverseFilter):
        pool = [other, wanted]  # the other one sorts first, as in a shared database
        if f.ids is not None:
            pool = [u for u in pool if u.id in f.ids]
        return pool[: f.limit]

    monkeypatch.setattr(graph_mod, "neo4j_list_universes", fake_list_universes)
    monkeypatch.setattr(graph_mod, "neo4j_list_entities", lambda f: SimpleNamespace(entities=[]))
    monkeypatch.setattr(graph_mod, "neo4j_list_relationships", lambda f: SimpleNamespace(relationships=[]))

    r = TestClient(app).get(f"/api/graph/universes/{wanted.id}/graph")

    assert r.status_code == 200, r.text
    assert "error" not in r.json(), r.json()
    root = r.json()["nodes"][0]
    assert root["id"] == str(wanted.id) and root["data"]["label"] == "Wanted"
    assert "Somebody Else's" not in r.text


def _entity(universe_id, name):
    return SimpleNamespace(
        id=uuid4(),
        universe_id=universe_id,
        name=name,
        entity_type="character",
        is_archetype=False,
        description=f"{name} description",
        state_tags=[],
    )


def test_ego_graph_centres_on_the_requested_entity_and_stays_in_its_universe(monkeypatch: pytest.MonkeyPatch):
    """The route once filtered with EntityFilter(id=...) and an unscoped relationship
    list: it centred on the universe's *first* entity and walked relationships from
    every universe. Relationships are now scoped to the universe in the query."""
    uid = uuid4()
    first = _entity(uid, "First")
    wanted = _entity(uid, "Wanted")
    friend = _entity(uid, "Friend")
    foreign = _entity(uuid4(), "Foreign")
    by_id = {e.id: e for e in (first, wanted, friend, foreign)}

    def rel(a, b, n):
        return SimpleNamespace(
            relationship_id=n, from_entity_id=a.id, to_entity_id=b.id, rel_type="KNOWS", category=None, tags=[]
        )

    rels = [rel(wanted, friend, 1), rel(wanted, foreign, 2)]  # the second crosses universes
    monkeypatch.setattr(graph_mod, "neo4j_get_entity", lambda eid: by_id.get(eid))
    monkeypatch.setattr(graph_mod, "neo4j_list_entities", lambda f: SimpleNamespace(entities=[first, wanted, friend]))
    seen_filters: list = []

    def list_rels(f):
        # Emulates the query's scope (tested in the data layer): both ends in f.universe_id.
        seen_filters.append(f)
        inside = [
            r
            for r in rels
            if by_id[r.from_entity_id].universe_id == by_id[r.to_entity_id].universe_id == f.universe_id
        ]
        return SimpleNamespace(relationships=inside)

    monkeypatch.setattr(graph_mod, "neo4j_list_relationships", list_rels)

    r = TestClient(app).get(f"/api/graph/universes/{uid}/graph/entity/{wanted.id}", params={"depth": 2})

    assert r.status_code == 200, r.text
    body = r.json()
    assert "error" not in body, body
    labels = {n["data"]["label"] for n in body["nodes"]}
    assert labels == {"Wanted", "Friend"}  # centred on Wanted; not First; never Foreign
    assert body["nodes"][0]["id"] == str(wanted.id)
    assert seen_filters and all(f.universe_id == uid for f in seen_filters)

    # An entity that lives in another universe is not found through this one.
    r = TestClient(app).get(f"/api/graph/universes/{uid}/graph/entity/{foreign.id}")
    assert r.json()["nodes"] == [] and "not found" in r.json()["error"]


def test_a_world_with_more_than_a_page_of_relationships_is_read_whole(monkeypatch: pytest.MonkeyPatch):
    """DL-14, M-8: an ingested book can pass 1000 edges; one page cut the graph short."""
    uid = uuid4()
    hub = _entity(uid, "Hub")
    spokes = [_entity(uid, f"S{i}") for i in range(1500)]
    by_id = {e.id: e for e in (hub, *spokes)}
    rels = [
        SimpleNamespace(relationship_id=i, from_entity_id=hub.id, to_entity_id=s.id, rel_type="KNOWS", category=None, tags=[])
        for i, s in enumerate(spokes)
    ]
    pages: list[tuple[int, int]] = []

    def list_rels(f):
        pages.append((f.limit, f.offset))
        assert f.universe_id == uid
        return SimpleNamespace(relationships=rels[f.offset : f.offset + f.limit], total=len(rels))

    monkeypatch.setattr(graph_mod, "neo4j_get_entity", lambda eid: by_id.get(eid))
    monkeypatch.setattr(graph_mod, "neo4j_list_entities", lambda f: SimpleNamespace(entities=[hub, *spokes]))
    monkeypatch.setattr(graph_mod, "neo4j_list_relationships", list_rels)

    # The last spoke's only edge is on the second page.
    last = spokes[-1]
    r = TestClient(app).get(f"/api/graph/universes/{uid}/graph/entity/{last.id}", params={"depth": 1})

    assert r.status_code == 200, r.text
    assert pages == [(1000, 0), (1000, 1000)]
    assert {n["data"]["label"] for n in r.json()["nodes"]} == {"S1499", "Hub"}
