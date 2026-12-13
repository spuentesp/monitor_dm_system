"""Game systems and what comes with a book are private until an admin publishes them (DL-20, DL-21)."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

import mongomock
import pytest

from monitor_data.schemas.game_systems import CoreMechanic, CoreMechanicType, GameSystemCreate, SuccessType
from monitor_data.schemas.random_tables import RandomTableCreate, RandomTableEntry, RandomTableFilter
from monitor_data.schemas.tone_profiles import ToneProfileCreate
from monitor_data.tenancy import OwnerViolationError, bind_owner
from monitor_data.tools.mongodb_tools import documents, game_systems, random_tables, tone_profiles

pytestmark = pytest.mark.unit

ALICE, BOB = str(uuid4()), str(uuid4())


class _Mongo:
    """mongomock behind both ways the tools reach a collection."""

    def __init__(self) -> None:
        self.db = mongomock.MongoClient()["monitor"]

    def get_collection(self, name: str) -> Any:
        return self.db[name]

    __getitem__ = get_collection


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> _Mongo:
    mongo = _Mongo()
    for module in (documents, game_systems, random_tables, tone_profiles):
        monkeypatch.setattr(module, "get_mongodb_client", lambda: mongo)
    monkeypatch.setattr("monitor_data.db.mongodb.get_mongodb_client", lambda: mongo)
    return mongo


def _system(name: str = "House Rules", **extra: Any) -> GameSystemCreate:
    extra.setdefault("hand_authored", True)
    mechanic = CoreMechanic(type=CoreMechanicType.D20, formula="1d20", success_type=SuccessType.MEET_OR_BEAT)
    return GameSystemCreate(name=name, description="d", core_mechanic=mechanic, **extra)


def _create(owner: str, name: str = "House Rules") -> UUID:
    with bind_owner(owner):
        return game_systems.mongodb_create_game_system(_system(name)).id


def _names(owner: str | None) -> set[str]:
    with bind_owner(owner):
        return {s.name for s in game_systems.mongodb_list_game_systems(include_builtin=False).systems}


def _document(db: _Mongo, owner: str | None) -> UUID:
    doc_id = uuid4()
    db["documents"].insert_one({"doc_id": str(doc_id), "source_id": str(uuid4()), "owner_id": owner})
    return doc_id


def test_a_system_is_private_until_published_and_again_after(db) -> None:
    sid = _create(ALICE)
    with bind_owner(BOB):
        assert game_systems.mongodb_get_game_system(sid) is None
    assert (_names(ALICE), _names(BOB)) == ({"House Rules"}, set())

    with bind_owner(ALICE):
        assert game_systems.mongodb_set_game_system_public(sid, True).is_public
    assert _names(BOB) == {"House Rules"}

    with bind_owner(BOB):  # any admin may withdraw one; the router checks who
        game_systems.mongodb_set_game_system_public(sid, False)
    assert (_names(ALICE), _names(BOB)) == ({"House Rules"}, set())


def test_builtin_systems_are_for_everybody(db) -> None:
    with bind_owner(BOB):
        listed = game_systems.mongodb_list_game_systems().systems
    assert listed and all(s.is_builtin for s in listed)


def test_publishing_shares_reading_not_writing(db) -> None:
    sid = _create(ALICE)
    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        game_systems.mongodb_set_game_system_public(sid, True)
    with bind_owner(ALICE):
        game_systems.mongodb_set_game_system_public(sid, True)
    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        game_systems.mongodb_delete_game_system(sid)


def test_an_ingested_system_belongs_to_the_books_uploader(db) -> None:
    """Ingest workers have no acting owner."""
    doc_id = _document(db, ALICE)
    created = game_systems.mongodb_create_game_system(_system(hand_authored=False, source_document_id=doc_id))
    assert created.owner_id == ALICE
    assert _names(BOB) == set()


def test_re_ingesting_a_published_book_keeps_it_published(db) -> None:
    doc_id = _document(db, ALICE)
    params = _system(hand_authored=False, source_document_id=doc_id)
    sid = game_systems.mongodb_create_game_system(params).id
    with bind_owner(ALICE):
        game_systems.mongodb_set_game_system_public(sid, True)
    assert game_systems.mongodb_create_game_system(params).is_public


def test_old_systems_get_the_owner_their_book_names(db) -> None:
    known, unknown = _document(db, ALICE), _document(db, None)
    for name, doc_id in (("Known", known), ("Unknown", unknown)):
        game_systems.mongodb_create_game_system(_system(name, hand_authored=False, source_document_id=doc_id))
    db["game_systems"].update_many({}, {"$unset": {"owner_id": "", "is_public": ""}})
    assert _names(ALICE) == set()

    assert game_systems.mongodb_assign_game_system_owners() == {"assigned": 1, "unowned": 1}
    assert (_names(ALICE), _names(BOB)) == ({"Known"}, set())

    game_systems.mongodb_claim_unowned_rules(BOB)
    assert (_names(ALICE), _names(BOB)) == ({"Known"}, {"Unknown"})


def test_borrowers_are_the_other_users(db) -> None:
    sid = _create(ALICE)
    db["knowledge_packs"].insert_many([{"owner_id": o, "game_system_id": str(sid)} for o in (ALICE, BOB)])
    db["chat_sessions"].insert_many([{"owner_id": o, "system_id": str(sid)} for o in (BOB, "carol", None)])
    assert game_systems.mongodb_count_game_system_borrowers(sid) == 2


def _table(name: str, **extra: Any) -> RandomTableCreate:
    entry = RandomTableEntry(min_roll=1, max_roll=6, value="loot")
    return RandomTableCreate(name=name, dice_formula="1d6", entries=[entry], **extra)


def test_tables_from_a_book_are_its_uploaders(db) -> None:
    mine = random_tables.mongodb_create_random_table(_table("From the book", owner_id=ALICE))
    random_tables.mongodb_create_random_table(_table("For everybody", is_public=True))
    random_tables.mongodb_create_random_table(_table("Nobody's"))

    def names(owner: str) -> set[str]:
        with bind_owner(owner):
            return {t.name for t in random_tables.mongodb_list_random_tables(RandomTableFilter(universe_ids=[])).tables}

    assert names(ALICE) == {"From the book", "For everybody"}
    assert names(BOB) == {"For everybody"}
    with bind_owner(BOB):
        assert random_tables.mongodb_get_random_table(mine.table_id) is None


def test_a_pack_tone_profile_is_its_owners(db) -> None:
    pack = uuid4()
    db["knowledge_packs"].insert_one({"pack_id": str(pack), "owner_id": ALICE})

    def make(name: str, **extra: Any) -> UUID:
        params = ToneProfileCreate(name=name, description="d", instruction="Speak so.", **extra)
        return tone_profiles.mongodb_create_tone_profile(params).profile_id

    ids = [make("shared"), make("old pack", pack_id=pack), make("stamped", owner_id=ALICE)]

    def names(owner: str) -> tuple[set[str], set[str]]:
        with bind_owner(owner):
            return (
                {p.name for p in tone_profiles.mongodb_list_tone_profiles().profiles},
                {p.name for p in tone_profiles.mongodb_get_tone_profiles_batch(ids)},
            )

    everything = {"shared", "old pack", "stamped"}
    assert names(ALICE) == (everything, everything)
    assert names(BOB) == ({"shared"}, {"shared"})
