"""
Marketplace listings — frozen, sanitized copies that other users import (MP-10, MP-11).

LAYER: 1 (data-layer)

A listing is a snapshot taken at publish time. Importing one copies its
payload into a new object owned by the importer; the publisher's source is
never shared live. The listing keeps the publisher's ``owner_id`` and
``source_ref`` internally, but the views returned to other users never carry
them (plan: docs/architecture/MARKETPLACE_PLAN.md).
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


class ListingKind(StrEnum):
    WORLD = "world"
    CHARACTER = "character"
    CHARACTER_TEMPLATE = "character_template"


class ListingStatus(StrEnum):
    PUBLISHED = "published"
    UNLISTED = "unlisted"  # hidden by the publisher
    REMOVED = "removed"  # taken down by an admin


ATTESTATION_STATEMENT = (
    "I have the right to share this content, including any material extracted from documents I uploaded."
)


class Attestation(BaseModel):
    """The publisher's statement that they may share ingested material (plan D3)."""

    statement: str = Field(min_length=1, max_length=500)
    by: str = Field(description="User id of the publisher who attested")
    at: datetime


def _clean_tags(tags: list[str]) -> list[str]:
    seen: list[str] = []
    for tag in tags:
        value = str(tag).strip().lower()[:40]
        if value and value not in seen:
            seen.append(value)
    return seen[:12]


class MarketplaceListingCreate(BaseModel):
    """Internal create shape (the router builds the payload, never the client)."""

    kind: ListingKind
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(default="", max_length=2000)
    tags: list[str] = Field(default_factory=list)
    payload: dict[str, Any]
    contains_ingested: bool = False
    attestation: Attestation | None = None
    source_ref: str = Field(min_length=1, max_length=200, description="Publisher's source id (private)")
    publisher_name: str = Field(default="", max_length=200)

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str]) -> list[str]:
        return _clean_tags(value)


class MarketplaceListingUpdate(BaseModel):
    """Publisher-editable metadata. The payload only changes by republishing."""

    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=2000)
    tags: list[str] | None = None

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _clean_tags(value)


class MarketplaceListing(BaseModel):
    """The stored listing (internal: carries owner_id and source_ref)."""

    listing_id: str
    owner_id: str | None
    kind: ListingKind
    title: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    status: ListingStatus
    payload: dict[str, Any] = Field(default_factory=dict)
    contains_ingested: bool = False
    attestation: Attestation | None = None
    source_ref: str = ""
    publisher_name: str = ""
    import_count: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None


class MarketplaceListingFilter(BaseModel):
    kind: ListingKind | None = None
    text: str | None = Field(default=None, max_length=200)
    tag: str | None = Field(default=None, max_length=40)
    #: Only this owner's listings (any status except removed) — "My listings".
    owner_id: str | None = None
    #: Include removed listings (admins only).
    include_removed: bool = False
    limit: int = Field(default=30, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class MarketplaceListingPage(BaseModel):
    listings: list[MarketplaceListing]
    total: int
    limit: int
    offset: int
