"""
Marketplace: publish worlds, characters and character templates
as frozen listings that other signed-in users import as their own copies.

Use cases: MP-10 (publish), MP-11 (browse and import).
Plan: docs/architecture/MARKETPLACE_PLAN.md

Visibility (``require_listing_visible``, wired as the ``listing_id`` resolver):
a published listing is visible to every signed-in user; an unlisted one only
to its publisher; a removed one only to admins. Anything else is the generic
404. Writes are publisher-only (admins remove/restore). Imports copy the
sanitized payload into a NEW object owned by the importer — the publisher's
source is never read or written on import.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from monitor_data.db.postgres import PostgresClient
from monitor_data.interop.marketplace_payloads import (
    build_world_payload,
    clean_world_payload,
    sanitize_character_card,
    sanitize_character_template,
    world_payload_counts,
)
from monitor_data.schemas.character_templates import CharacterTemplateCreate
from monitor_data.schemas.marketplace import (
    ATTESTATION_STATEMENT,
    Attestation,
    ListingKind,
    ListingStatus,
    MarketplaceListing,
    MarketplaceListingCreate,
    MarketplaceListingFilter,
    MarketplaceListingUpdate,
)
from monitor_data.tools.mongodb_tools.character_templates import (
    mongodb_create_character_template,
    mongodb_get_character_template,
)
from monitor_data.tools.mongodb_tools.marketplace import (
    ListingStatusForbidden,
    mongodb_create_marketplace_listing,
    mongodb_increment_marketplace_import_count,
    mongodb_list_marketplace_listings,
    mongodb_republish_marketplace_listing,
    mongodb_set_marketplace_listing_status,
    mongodb_update_marketplace_listing,
)

from monitor_ui.auth import Principal, get_current_user, get_postgres, is_local_mode, require_admin
from monitor_ui.ownership import (
    require_character_owner,
    require_listing_visible,
    require_universe_owner,
    resource_route_guard,
)

log = structlog.get_logger()

router = APIRouter(dependencies=[Depends(resource_route_guard)])

_NOT_FOUND = "Not found"


# ---------------------------------------------------------------------------
# Publisher check (visibility lives in ownership.require_listing_visible)
# ---------------------------------------------------------------------------


def _require_publisher(listing: MarketplaceListing, principal: Principal) -> None:
    """Publisher-only actions on a listing the caller can already see → 403."""
    if is_local_mode(principal) or listing.owner_id == str(principal.user_id):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the publisher can change this listing")


# ---------------------------------------------------------------------------
# Views — never expose owner_id or source_ref to other users
# ---------------------------------------------------------------------------


class ListingView(BaseModel):
    listing_id: str
    kind: ListingKind
    title: str
    summary: str
    tags: list[str]
    status: ListingStatus
    publisher_name: str
    contains_ingested: bool
    import_count: int
    created_at: datetime | None
    updated_at: datetime | None
    is_mine: bool
    #: Item counts for world listings (entities, facts, axioms, relationships).
    counts: dict[str, int] | None = None


class ListingDetailView(ListingView):
    payload: dict[str, Any]


class ListingPageView(BaseModel):
    listings: list[ListingView]
    total: int
    limit: int
    offset: int


def _view(listing: MarketplaceListing, principal: Principal) -> ListingView:
    return ListingView(
        listing_id=listing.listing_id,
        kind=listing.kind,
        title=listing.title,
        summary=listing.summary,
        tags=listing.tags,
        status=listing.status,
        publisher_name=listing.publisher_name,
        contains_ingested=listing.contains_ingested,
        import_count=listing.import_count,
        created_at=listing.created_at,
        updated_at=listing.updated_at,
        is_mine=listing.owner_id == str(principal.user_id),
        counts=world_payload_counts(listing.payload) if listing.kind == ListingKind.WORLD else None,
    )


def _detail(listing: MarketplaceListing, principal: Principal) -> ListingDetailView:
    return ListingDetailView(**_view(listing, principal).model_dump(), payload=listing.payload)


# ---------------------------------------------------------------------------
# Building payloads from the caller's own sources
# ---------------------------------------------------------------------------


class _Built(BaseModel):
    payload: dict[str, Any]
    contains_ingested: bool = False
    default_title: str


def _owner_filter(principal: Principal) -> str | None:
    return None if is_local_mode(principal) else str(principal.user_id)


async def _build_payload(kind: ListingKind, source: str, principal: Principal, db: PostgresClient) -> _Built:
    """Snapshot one of the caller's own sources into a sanitized payload (404 if not theirs)."""
    if kind == ListingKind.CHARACTER_TEMPLATE:
        template = mongodb_get_character_template(source, owner_id=_owner_filter(principal))
        if template is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        payload = sanitize_character_template(template.model_dump())
        return _Built(payload=payload, default_title=payload["name"])
    if kind == ListingKind.CHARACTER:
        from monitor_ui.routers.entities import character_card_for

        doc = await require_character_owner(principal, source)
        if doc.get("is_template"):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        card = character_card_for(source)
        if card is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
        payload = sanitize_character_card(card)
        return _Built(payload=payload, default_title=payload["data"]["name"])
    # World: setting canon only (no play history), from a universe the caller owns.
    from monitor_data.tools.neo4j_tools.world_export import neo4j_export_world_canon

    row = await require_universe_owner(db, principal, source)
    if row.get("kind") == "conversatory":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    export = await asyncio.to_thread(neo4j_export_world_canon, source)
    try:
        payload = build_world_payload(export)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND) from None
    from monitor_data.tools.mongodb_tools.marketplace import mongodb_universe_has_ingested_content

    ingested = bool(export.get("has_source_provenance")) or await asyncio.to_thread(
        mongodb_universe_has_ingested_content, source
    )
    return _Built(payload=payload, contains_ingested=ingested, default_title=payload["universe"]["name"])


#: Mongo documents max out at 16 MB; leave room for the listing's own fields.
MAX_PAYLOAD_BYTES = 12 * 1024 * 1024


def _check_size(built: _Built) -> None:
    size = len(json.dumps(built.payload, default=str).encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"This is too large to publish ({size // (1024 * 1024)} MB; the limit is "
            f"{MAX_PAYLOAD_BYTES // (1024 * 1024)} MB).",
        )


def _attestation(built: _Built, attest: bool, principal: Principal) -> Attestation | None:
    if not built.contains_ingested:
        return None
    if not attest:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This content includes material extracted from uploaded documents. "
            "Confirm you have the right to share it (attest=true).",
        )
    return Attestation(statement=ATTESTATION_STATEMENT, by=str(principal.user_id), at=datetime.now(UTC))


async def _publisher_name(db: PostgresClient, principal: Principal) -> str:
    if is_local_mode(principal):
        return "local"
    user = await db.user_get_by_id(principal.user_id)
    if not user:
        return ""
    return str(user.get("display_name") or user.get("username") or "")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


class PublishRequest(BaseModel):
    kind: ListingKind
    #: Id of the caller's character / character template (named ``source`` —
    #: ``source_id`` is the ingest-source guard parameter).
    source: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str = Field(default="", max_length=2000)
    tags: list[str] = Field(default_factory=list)
    attest: bool = False


class RepublishRequest(BaseModel):
    attest: bool = False


class ImportResult(BaseModel):
    kind: ListingKind
    created_id: str
    name: str
    #: World imports: what was created, and items that could not be.
    counts: dict[str, int] | None = None
    error_count: int = 0


@router.get("/listings", response_model=ListingPageView)
async def list_listings(
    kind: ListingKind | None = None,
    q: str | None = Query(default=None, max_length=200),
    tag: str | None = Query(default=None, max_length=40),
    mine: bool = False,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    principal: Principal = Depends(get_current_user),
) -> ListingPageView:
    """Browse published listings, or ``mine=true`` for the caller's own (incl. unlisted)."""
    page = mongodb_list_marketplace_listings(
        MarketplaceListingFilter(
            kind=kind,
            text=q,
            tag=tag,
            owner_id=str(principal.user_id) if mine else None,
            limit=limit,
            offset=offset,
        )
    )
    return ListingPageView(
        listings=[_view(item, principal) for item in page.listings],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("/listings", response_model=ListingDetailView, status_code=201)
async def publish_listing(
    body: PublishRequest,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    """Publish a frozen copy of one of the caller's characters or templates (MP-10)."""
    built = await _build_payload(body.kind, body.source, principal, db)
    _check_size(built)
    attestation = _attestation(built, body.attest, principal)
    listing = mongodb_create_marketplace_listing(
        MarketplaceListingCreate(
            kind=body.kind,
            title=body.title or built.default_title,
            summary=body.summary,
            tags=body.tags,
            payload=built.payload,
            contains_ingested=built.contains_ingested,
            attestation=attestation,
            source_ref=body.source,
            publisher_name=await _publisher_name(db, principal),
        ),
        owner_id=str(principal.user_id),
    )
    log.info("marketplace_listing_published", listing_id=listing.listing_id, kind=listing.kind.value)
    return _detail(listing, principal)


@router.get("/listings/{listing_id}", response_model=ListingDetailView)
async def get_listing(
    listing_id: str,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    listing = await require_listing_visible(db, principal, listing_id)
    return _detail(listing, principal)


@router.patch("/listings/{listing_id}", response_model=ListingDetailView)
async def update_listing(
    listing_id: str,
    body: MarketplaceListingUpdate,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    listing = await require_listing_visible(db, principal, listing_id)
    _require_publisher(listing, principal)
    updated = mongodb_update_marketplace_listing(listing.listing_id, body)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _detail(updated, principal)


@router.post("/listings/{listing_id}/republish", response_model=ListingDetailView)
async def republish_listing(
    listing_id: str,
    body: RepublishRequest,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    """Replace the frozen copy with the source's current state (publisher only)."""
    listing = await require_listing_visible(db, principal, listing_id)
    _require_publisher(listing, principal)
    try:
        built = await _build_payload(listing.kind, listing.source_ref, principal, db)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The original no longer exists, so this listing cannot be republished.",
            ) from None
        raise
    _check_size(built)
    attestation = _attestation(built, body.attest, principal)
    updated = mongodb_republish_marketplace_listing(
        listing.listing_id,
        built.payload,
        contains_ingested=built.contains_ingested,
        attestation=attestation.model_dump(mode="python") if attestation else None,
    )
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _detail(updated, principal)


async def _set_status(listing_id: str, target: ListingStatus, principal: Principal, db: PostgresClient) -> Any:
    listing = await require_listing_visible(db, principal, listing_id)
    _require_publisher(listing, principal)
    try:
        updated = mongodb_set_marketplace_listing_status(listing.listing_id, target)
    except ListingStatusForbidden as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _detail(updated, principal)


@router.post("/listings/{listing_id}/unlist", response_model=ListingDetailView)
async def unlist_listing(
    listing_id: str,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    """Hide a listing from the marketplace. Copies already imported are unaffected."""
    result: ListingDetailView = await _set_status(listing_id, ListingStatus.UNLISTED, principal, db)
    return result


@router.post("/listings/{listing_id}/relist", response_model=ListingDetailView)
async def relist_listing(
    listing_id: str,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    result: ListingDetailView = await _set_status(listing_id, ListingStatus.PUBLISHED, principal, db)
    return result


@router.post("/listings/{listing_id}/remove", response_model=ListingDetailView)
async def remove_listing(
    listing_id: str,
    principal: Principal = Depends(require_admin),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    """Admin takedown: the listing disappears for everyone but admins."""
    listing = await require_listing_visible(db, principal, listing_id)
    updated = mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.REMOVED, as_admin=True)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    log.info("marketplace_listing_removed", listing_id=listing.listing_id)
    return _detail(updated, principal)


@router.post("/listings/{listing_id}/restore", response_model=ListingDetailView)
async def restore_listing(
    listing_id: str,
    principal: Principal = Depends(require_admin),
    db: PostgresClient = Depends(get_postgres),
) -> ListingDetailView:
    listing = await require_listing_visible(db, principal, listing_id)
    updated = mongodb_set_marketplace_listing_status(listing.listing_id, ListingStatus.PUBLISHED, as_admin=True)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    return _detail(updated, principal)


@router.post("/listings/{listing_id}/import", response_model=ImportResult, status_code=201)
async def import_listing(
    listing_id: str,
    principal: Principal = Depends(get_current_user),
    db: PostgresClient = Depends(get_postgres),
) -> ImportResult:
    """Copy a published listing into a new object owned by the caller (MP-11)."""
    listing = await require_listing_visible(db, principal, listing_id)
    if listing.status != ListingStatus.PUBLISHED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_NOT_FOUND)
    owner_id = str(principal.user_id)
    try:
        if listing.kind == ListingKind.CHARACTER_TEMPLATE:
            fields = sanitize_character_template(listing.payload)
            template = mongodb_create_character_template(CharacterTemplateCreate(**fields), owner_id=owner_id)
            result = ImportResult(kind=listing.kind, created_id=template.template_id, name=template.name)
        elif listing.kind == ListingKind.CHARACTER:
            from monitor_ui.routers.character_cards import parse_character_card_with_book
            from monitor_ui.routers.entities import create_character_with_lorebook

            card = sanitize_character_card(listing.payload)
            create, entries, scan_config = parse_character_card_with_book(
                json.dumps(card).encode("utf-8"), content_type="application/json", filename="listing.json"
            )
            doc = create_character_with_lorebook(create, entries, scan_config, owner_id=owner_id)
            result = ImportResult(kind=listing.kind, created_id=str(doc.get("id")), name=create.name)
        else:
            result = await _import_world(listing, principal, db)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    mongodb_increment_marketplace_import_count(listing.listing_id)
    log.info("marketplace_listing_imported", listing_id=listing.listing_id, kind=listing.kind.value)
    return result


async def _import_world(listing: MarketplaceListing, principal: Principal, db: PostgresClient) -> ImportResult:
    """Create a new multiverse + universe owned by the caller and commit the payload into it."""
    from monitor_agents.canonkeeper.agent import CanonKeeper

    from monitor_ui.routers.ingest_shared import register_setting_owner

    world = clean_world_payload(listing.payload)
    name = world["universe"]["name"] or listing.title
    multiverse_id, universe_id = await asyncio.to_thread(_create_imported_setting, world["universe"], name)
    await register_setting_owner(db, principal, multiverse_id, universe_id, name)
    outcome = await CanonKeeper().import_world_payload(world, universe_id=universe_id, listing_id=listing.listing_id)
    return ImportResult(
        kind=listing.kind,
        created_id=str(universe_id),
        name=name,
        counts=outcome["counts"],
        error_count=outcome["error_count"],
    )


def _create_imported_setting(universe: dict[str, Any], name: str) -> tuple[UUID, UUID]:
    """A new multiverse + universe for an imported world.

    Unlike the ingestion helper, the result is an ordinary world (not a
    template) and keeps the listing's description, genre, tone and tech level.
    """
    from monitor_data.schemas.universe import MultiverseCreate, UniverseCreate
    from monitor_data.tools.neo4j_tools import (
        neo4j_create_multiverse,
        neo4j_create_universe,
        neo4j_ensure_omniverse,
    )

    omni = neo4j_ensure_omniverse()
    multiverse = neo4j_create_multiverse(
        MultiverseCreate(
            omniverse_id=UUID(omni["omniverse_id"]),
            name=name,
            system_name=name,
            description="Imported from the marketplace.",
            is_template=False,
            source_document_id=None,
            parent_multiverse_id=None,
        )
    )
    created = neo4j_create_universe(
        UniverseCreate(
            multiverse_id=multiverse.id,
            name=name,
            description=universe.get("description") or "",
            genre=universe.get("genre") or None,
            tone=universe.get("tone") or None,
            tech_level=universe.get("tech_level") or None,
            parent_universe_id=None,
            is_template=False,
            default_game_system_id=None,
        )
    )
    return multiverse.id, created.id
