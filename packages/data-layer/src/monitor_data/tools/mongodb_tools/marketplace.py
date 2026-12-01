"""
MongoDB tools for marketplace listings (MP-10, MP-11).

LAYER: 1 (data-layer)
Authority: MongoDB

Listings are rootless documents in ``marketplace_listings`` carrying the
publisher's ``owner_id``. Reads are not owner-scoped (other users browse
published listings); the visibility rule lives in the UI backend resolver.
Writes assert the acting owner at the tool boundary, like every other
owner-stamped rootless document.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from monitor_data.db.mongodb import get_mongodb_client
from monitor_data.schemas.marketplace import (
    ListingStatus,
    MarketplaceListing,
    MarketplaceListingCreate,
    MarketplaceListingFilter,
    MarketplaceListingPage,
    MarketplaceListingUpdate,
)
from monitor_data.tenancy import acting_owner, assert_owner_match

COLLECTION = "marketplace_listings"


class ListingStatusForbidden(Exception):
    """A publisher tried to remove, or relist, an admin-removed listing."""


def _collection() -> Any:
    return get_mongodb_client().get_collection(COLLECTION)


def _to_model(doc: dict[str, Any]) -> MarketplaceListing:
    return MarketplaceListing(**{k: v for k, v in doc.items() if k != "_id"})


def _assert_stored_owner(listing_id: str) -> dict[str, Any] | None:
    """Fail closed when an owner is bound and the stored listing is not theirs."""
    doc: dict[str, Any] | None = _collection().find_one({"listing_id": listing_id})
    if doc is not None and acting_owner() is not None:
        assert_owner_match(resource="marketplace_listing", direct_owner_id=doc.get("owner_id"))
    return doc


def mongodb_create_marketplace_listing(params: MarketplaceListingCreate, owner_id: str) -> MarketplaceListing:
    """Publish a listing stamped with ``owner_id`` (must be the acting owner)."""
    assert_owner_match(resource="marketplace_listing", direct_owner_id=owner_id)
    if params.contains_ingested and params.attestation is None:
        raise ValueError("listing carries ingested content but no attestation")
    now = datetime.now(UTC)
    doc = params.model_dump(mode="python")
    doc.update(
        {
            "listing_id": str(uuid4()),
            "owner_id": owner_id,
            "status": ListingStatus.PUBLISHED.value,
            "kind": params.kind.value,
            "import_count": 0,
            "created_at": now,
            "updated_at": now,
        }
    )
    _collection().insert_one(doc)
    return _to_model(doc)


def mongodb_get_marketplace_listing(listing_id: UUID | str) -> MarketplaceListing | None:
    """Fetch one listing, any status (callers apply the visibility rule)."""
    doc = _collection().find_one({"listing_id": str(listing_id)})
    return _to_model(doc) if doc else None


def mongodb_list_marketplace_listings(filters: MarketplaceListingFilter) -> MarketplaceListingPage:
    """List listings, newest first.

    Without ``owner_id`` only published listings are returned (the browse
    view). With ``owner_id`` that owner's published and unlisted listings are
    returned ("My listings"). Removed listings appear only with
    ``include_removed``.
    """
    query: dict[str, Any] = {}
    if filters.owner_id is not None:
        query["owner_id"] = filters.owner_id
        statuses = [ListingStatus.PUBLISHED.value, ListingStatus.UNLISTED.value]
    else:
        statuses = [ListingStatus.PUBLISHED.value]
    if filters.include_removed:
        statuses.append(ListingStatus.REMOVED.value)
    query["status"] = {"$in": statuses}
    if filters.kind is not None:
        query["kind"] = filters.kind.value
    if filters.tag:
        query["tags"] = filters.tag.strip().lower()
    if filters.text:
        pattern = re.escape(filters.text.strip())
        query["$or"] = [
            {"title": {"$regex": pattern, "$options": "i"}},
            {"summary": {"$regex": pattern, "$options": "i"}},
        ]
    coll = _collection()
    total = coll.count_documents(query)
    cursor = coll.find(query).sort("updated_at", -1).skip(filters.offset).limit(filters.limit)
    return MarketplaceListingPage(
        listings=[_to_model(d) for d in cursor],
        total=total,
        limit=filters.limit,
        offset=filters.offset,
    )


def mongodb_update_marketplace_listing(
    listing_id: UUID | str, params: MarketplaceListingUpdate
) -> MarketplaceListing | None:
    """Edit a listing's title, summary or tags (publisher only)."""
    lid = str(listing_id)
    if _assert_stored_owner(lid) is None:
        return None
    updates = params.model_dump(exclude_none=True)
    if updates:
        updates["updated_at"] = datetime.now(UTC)
        _collection().update_one({"listing_id": lid}, {"$set": updates})
    return mongodb_get_marketplace_listing(lid)


def mongodb_republish_marketplace_listing(
    listing_id: UUID | str,
    payload: dict[str, Any],
    *,
    contains_ingested: bool,
    attestation: dict[str, Any] | None,
) -> MarketplaceListing | None:
    """Replace a listing's frozen payload with a fresh copy (publisher only)."""
    lid = str(listing_id)
    if _assert_stored_owner(lid) is None:
        return None
    if contains_ingested and attestation is None:
        raise ValueError("listing carries ingested content but no attestation")
    _collection().update_one(
        {"listing_id": lid},
        {
            "$set": {
                "payload": payload,
                "contains_ingested": contains_ingested,
                "attestation": attestation,
                "updated_at": datetime.now(UTC),
            }
        },
    )
    return mongodb_get_marketplace_listing(lid)


def mongodb_set_marketplace_listing_status(
    listing_id: UUID | str, status: ListingStatus, *, as_admin: bool = False
) -> MarketplaceListing | None:
    """Change a listing's status.

    The publisher may switch between published and unlisted. Only an admin
    (``as_admin=True``, checked by the caller) may set or clear ``removed``;
    a removed listing cannot be relisted by its publisher.
    """
    lid = str(listing_id)
    doc = _collection().find_one({"listing_id": lid}) if as_admin else _assert_stored_owner(lid)
    if doc is None:
        return None
    if not as_admin and (status == ListingStatus.REMOVED or doc.get("status") == ListingStatus.REMOVED.value):
        raise ListingStatusForbidden("only an admin can remove or restore a listing")
    _collection().update_one(
        {"listing_id": lid},
        {"$set": {"status": status.value, "updated_at": datetime.now(UTC)}},
    )
    return mongodb_get_marketplace_listing(lid)


def mongodb_increment_marketplace_import_count(listing_id: UUID | str) -> None:
    """Count one import. Any signed-in importer may trigger it."""
    _collection().update_one({"listing_id": str(listing_id)}, {"$inc": {"import_count": 1}})


def mongodb_universe_has_ingested_content(universe_id: UUID | str) -> bool:
    """True when anything ingested may have reached this universe's canon (MP-10).

    A second signal beside Neo4j ``SUPPORTED_BY -> Source`` edges, which not
    every commit path writes (entities, for one): an ingestion job targeting
    the universe, or a proposal for it that came from an ingestion job or a
    knowledge pack. Conservative on purpose — a hand-made pack also counts,
    which only means the publisher is asked to attest.
    """
    uid = str(universe_id)
    db = get_mongodb_client()
    if db.get_collection("ingestion_jobs").find_one({"universe_id": uid}, {"_id": 1}) is not None:
        return True
    proposal = db.get_collection("proposed_changes").find_one(
        {"universe_id": uid, "source": {"$regex": "^(ingestion_job|knowledge_pack):"}},
        {"_id": 1},
    )
    return proposal is not None
