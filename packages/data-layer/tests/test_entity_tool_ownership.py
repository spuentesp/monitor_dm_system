"""neo4j_create/update/delete_entity assert ownership at the tool boundary.

Found in the 2026-12-01 usability test: a user could create entities in
another user's universe, because the HTTP layer only guards path/query ids
and these tools — the intended fail-closed backstop — never asserted.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from monitor_data import tenancy
from monitor_data.schemas.base import EntityType
from monitor_data.schemas.entities import EntityCreate, EntityUpdate
from monitor_data.tenancy import OwnerViolationError, bind_owner
from monitor_data.tools.neo4j_tools import entities as entity_tools

ME, THEM = str(uuid4()), str(uuid4())
MY_WORLD, THEIR_WORLD = str(uuid4()), str(uuid4())
MY_ENTITY, THEIR_ENTITY = str(uuid4()), str(uuid4())


class _GraphTouched(Exception):
    """Raised by the stand-in graph client: the assertion must come first."""


@pytest.fixture(autouse=True)
def fakes(monkeypatch: pytest.MonkeyPatch):
    owns = {(ME, MY_WORLD), (THEM, THEIR_WORLD)}
    consulted: list[tuple[str, str]] = []

    def registry(universe_id: str, owner_id: str) -> bool:
        consulted.append((universe_id, owner_id))
        return (owner_id, universe_id) in owns

    universe_of = {MY_ENTITY: MY_WORLD, THEIR_ENTITY: THEIR_WORLD}
    monkeypatch.setattr(tenancy, "_registry_owns_universe", registry)
    monkeypatch.setattr(tenancy, "universe_of_entity", lambda eid: universe_of.get(str(eid)))

    def no_graph():
        raise _GraphTouched

    monkeypatch.setattr(entity_tools, "get_neo4j_client", no_graph)
    return consulted


def _create(universe_id: str) -> EntityCreate:
    return EntityCreate(universe_id=universe_id, name="Intruder", entity_type=EntityType.CHARACTER)


def test_foreign_universe_create_is_refused_before_the_graph():
    with bind_owner(ME), pytest.raises(OwnerViolationError):
        entity_tools.neo4j_create_entity(_create(THEIR_WORLD))


def test_own_universe_create_passes_the_gate():
    with bind_owner(ME), pytest.raises(_GraphTouched):  # got past the assertion, into the graph
        entity_tools.neo4j_create_entity(_create(MY_WORLD))


def test_foreign_entity_update_and_delete_are_refused():
    with bind_owner(ME):
        with pytest.raises(OwnerViolationError):
            entity_tools.neo4j_update_entity(THEIR_ENTITY, EntityUpdate(name="Hacked"))  # type: ignore[arg-type]
        with pytest.raises(OwnerViolationError):
            entity_tools.neo4j_delete_entity(THEIR_ENTITY, force=True)  # type: ignore[arg-type]


def test_own_entity_update_and_delete_pass_the_gate():
    with bind_owner(ME):
        with pytest.raises(_GraphTouched):
            entity_tools.neo4j_update_entity(MY_ENTITY, EntityUpdate(name="Fine"))  # type: ignore[arg-type]
        with pytest.raises(_GraphTouched):
            entity_tools.neo4j_delete_entity(MY_ENTITY, force=True)  # type: ignore[arg-type]


def test_without_an_owner_nothing_is_asserted(fakes):
    """Local mode, scripts and workers bind no owner: behaviour is unchanged."""
    with pytest.raises(_GraphTouched):
        entity_tools.neo4j_create_entity(_create(THEIR_WORLD))
    assert fakes == []  # the registry was never consulted


def test_batch_delete_reports_the_entities_it_deleted(monkeypatch):
    """The batch tool looked for result["status"] == "deleted", a key the single
    delete never returns, so a batch that deleted everything reported every
    entity as failed."""
    ids = [uuid4(), uuid4()]
    monkeypatch.setattr(
        entity_tools, "neo4j_delete_entity", lambda eid, force=False: {"entity_id": str(eid), "deleted": True}
    )

    out = entity_tools.neo4j_batch_delete_entities(ids, force=True)

    assert out["succeeded"] == 2 and out["failed"] == 0 and out["errors"] == []
    assert out["deleted"] == [str(i) for i in ids]
