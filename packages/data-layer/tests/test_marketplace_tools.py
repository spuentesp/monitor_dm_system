"""MP-10/MP-11: marketplace listing tools (mongomock) and their owner checks."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from monitor_data.db.mongodb import MongoDBClient
from monitor_data.schemas.marketplace import (
    Attestation,
    ListingKind,
    ListingStatus,
    MarketplaceListingCreate,
    MarketplaceListingFilter,
    MarketplaceListingUpdate,
)
from monitor_data.tenancy import OwnerViolationError, bind_owner
from monitor_data.tools.mongodb_tools import marketplace as market
from monitor_data.tools.mongodb_tools.marketplace import (
    ListingStatusForbidden,
    mongodb_create_marketplace_listing,
    mongodb_get_marketplace_listing,
    mongodb_increment_marketplace_import_count,
    mongodb_list_marketplace_listings,
    mongodb_republish_marketplace_listing,
    mongodb_set_marketplace_listing_status,
    mongodb_update_marketplace_listing,
)

ALICE = str(uuid4())
BOB = str(uuid4())


@pytest.fixture(autouse=True)
def mongo(monkeypatch: pytest.MonkeyPatch):
    import mongomock

    client = mongomock.MongoClient()
    holder = MongoDBClient()
    holder._client = client
    holder._db = client["monitor"]
    holder._indexes_created = True
    monkeypatch.setattr(market, "get_mongodb_client", lambda: holder)
    return holder


def _create(owner: str = ALICE, **over):
    params = {
        "kind": ListingKind.CHARACTER_TEMPLATE,
        "title": "Varys",
        "summary": "A spymaster",
        "tags": ["Intrigue", "intrigue", " NPC "],
        "payload": {"name": "Varys"},
        "source_ref": str(uuid4()),
        "publisher_name": "alice",
    }
    params.update(over)
    with bind_owner(owner):
        return mongodb_create_marketplace_listing(MarketplaceListingCreate(**params), owner_id=owner)


def test_create_stamps_owner_status_and_clean_tags() -> None:
    listing = _create()

    assert listing.owner_id == ALICE
    assert listing.status == ListingStatus.PUBLISHED
    assert listing.tags == ["intrigue", "npc"]
    assert listing.import_count == 0
    stored = mongodb_get_marketplace_listing(listing.listing_id)
    assert stored is not None
    assert stored.model_dump(exclude={"created_at", "updated_at"}) == listing.model_dump(
        exclude={"created_at", "updated_at"}
    )


def test_create_for_another_owner_is_refused() -> None:
    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        mongodb_create_marketplace_listing(
            MarketplaceListingCreate(kind=ListingKind.CHARACTER, title="x", payload={}, source_ref="s"),
            owner_id=ALICE,
        )


def test_ingested_content_requires_attestation() -> None:
    with pytest.raises(ValueError):
        _create(contains_ingested=True)

    attested = _create(
        contains_ingested=True,
        attestation=Attestation(statement="I may share this", by=ALICE, at=datetime.now(UTC)),
    )
    assert attested.attestation is not None


def test_browse_lists_published_only_and_filters() -> None:
    world = _create(kind=ListingKind.WORLD, title="Duneworld", tags=["desert"])
    hidden = _create(title="Hidden")
    with bind_owner(ALICE):
        mongodb_set_marketplace_listing_status(hidden.listing_id, ListingStatus.UNLISTED)
    _create(owner=BOB, title="Bob's spy", summary="sneaky")

    page = mongodb_list_marketplace_listings(MarketplaceListingFilter())
    titles = {item.title for item in page.listings}
    assert titles == {"Duneworld", "Bob's spy"}
    assert page.total == 2

    worlds = mongodb_list_marketplace_listings(MarketplaceListingFilter(kind=ListingKind.WORLD))
    assert [w.listing_id for w in worlds.listings] == [world.listing_id]
    assert mongodb_list_marketplace_listings(MarketplaceListingFilter(tag="DESERT")).total == 1
    assert mongodb_list_marketplace_listings(MarketplaceListingFilter(text="sneak")).total == 1
    # Regex metacharacters in the search text are literal.
    assert mongodb_list_marketplace_listings(MarketplaceListingFilter(text=".*")).total == 0


def test_my_listings_include_unlisted_but_not_removed() -> None:
    kept = _create(title="kept")
    unlisted = _create(title="unlisted")
    removed = _create(title="removed")
    with bind_owner(ALICE):
        mongodb_set_marketplace_listing_status(unlisted.listing_id, ListingStatus.UNLISTED)
    mongodb_set_marketplace_listing_status(removed.listing_id, ListingStatus.REMOVED, as_admin=True)

    mine = mongodb_list_marketplace_listings(MarketplaceListingFilter(owner_id=ALICE))
    assert {item.listing_id for item in mine.listings} == {kept.listing_id, unlisted.listing_id}
    admin = mongodb_list_marketplace_listings(MarketplaceListingFilter(owner_id=ALICE, include_removed=True))
    assert admin.total == 3


def test_only_the_publisher_updates_or_republishes() -> None:
    listing = _create()

    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        mongodb_update_marketplace_listing(listing.listing_id, MarketplaceListingUpdate(title="hijack"))
    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        mongodb_republish_marketplace_listing(
            listing.listing_id, {"name": "evil"}, contains_ingested=False, attestation=None
        )

    with bind_owner(ALICE):
        updated = mongodb_update_marketplace_listing(
            listing.listing_id, MarketplaceListingUpdate(title="Varys II", tags=["Spy"])
        )
        republished = mongodb_republish_marketplace_listing(
            listing.listing_id, {"name": "Varys II"}, contains_ingested=False, attestation=None
        )
    assert updated is not None and updated.title == "Varys II" and updated.tags == ["spy"]
    assert republished is not None and republished.payload == {"name": "Varys II"}


def test_republish_with_ingested_content_requires_attestation() -> None:
    listing = _create()
    with bind_owner(ALICE), pytest.raises(ValueError):
        mongodb_republish_marketplace_listing(listing.listing_id, {}, contains_ingested=True, attestation=None)


def test_publisher_cannot_remove_or_relist_a_removed_listing() -> None:
    listing = _create()

    with bind_owner(ALICE), pytest.raises(ListingStatusForbidden):
        mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.REMOVED)
    mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.REMOVED, as_admin=True)
    with bind_owner(ALICE), pytest.raises(ListingStatusForbidden):
        mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.PUBLISHED)
    with bind_owner(BOB), pytest.raises(OwnerViolationError):
        mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.UNLISTED)


def test_missing_listing_returns_none() -> None:
    missing = str(uuid4())
    with bind_owner(ALICE):
        assert mongodb_update_marketplace_listing(missing, MarketplaceListingUpdate(title="x")) is None
        assert mongodb_set_marketplace_listing_status(missing, ListingStatus.UNLISTED) is None
    assert mongodb_get_marketplace_listing(missing) is None


def test_import_count_increments() -> None:
    listing = _create()
    mongodb_increment_marketplace_import_count(listing.listing_id)
    mongodb_increment_marketplace_import_count(listing.listing_id)

    stored = mongodb_get_marketplace_listing(listing.listing_id)
    assert stored is not None and stored.import_count == 2


def test_ingested_content_signal(mongo) -> None:
    from monitor_data.tools.mongodb_tools.marketplace import mongodb_universe_has_ingested_content

    plain, ingested, packed = (str(uuid4()) for _ in range(3))
    db = mongo
    db.get_collection("proposed_changes").insert_one({"universe_id": plain, "source": "scene:abc"})
    db.get_collection("ingestion_jobs").insert_one({"universe_id": ingested})
    db.get_collection("proposed_changes").insert_one({"universe_id": packed, "source": f"knowledge_pack:{uuid4()}"})

    assert mongodb_universe_has_ingested_content(plain) is False
    assert mongodb_universe_has_ingested_content(ingested) is True
    assert mongodb_universe_has_ingested_content(packed) is True
