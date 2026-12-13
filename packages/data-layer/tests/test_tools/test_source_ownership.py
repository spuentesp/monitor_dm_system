"""A source belongs to whoever uploaded it, whatever jobs others get for it (SYS-6, I-1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import mongomock
import pytest

from monitor_data.tools.mongodb_tools import documents

pytestmark = pytest.mark.unit

T0 = datetime(2026, 12, 1, tzinfo=UTC)
ALICE, BOB = "alice-id", "bob-id"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch):
    database = mongomock.MongoClient()["monitor"]
    monkeypatch.setattr(documents, "get_mongodb_client", lambda: database)
    return database


def _document(source_id: str, owner_id: str | None, content_hash: str = "same-bytes") -> dict:
    return {
        "doc_id": str(uuid4()),
        "source_id": source_id,
        "universe_id": str(uuid4()),
        "title": "Book",
        "filename": "book.txt",
        "file_type": "txt",
        "minio_ref": "ref",
        "content_hash": content_hash,
        "extraction_status": "pending",
        "owner_id": owner_id,
        "created_at": T0,
    }


def _job(source_id: str, owner_id: str | None, status: str, days: int) -> dict:
    return {"source_id": source_id, "owner_id": owner_id, "status": status, "created_at": T0 + timedelta(days=days)}


def test_another_users_later_job_does_not_take_the_source(db) -> None:
    sid = str(uuid4())
    db["documents"].insert_one(_document(sid, ALICE))
    db["ingestion_jobs"].insert_one(_job(sid, BOB, "completed", 1))
    assert documents.mongodb_source_owner(sid) == ALICE


def test_an_old_document_without_owner_belongs_to_its_first_real_job(db) -> None:
    sid = str(uuid4())
    db["documents"].insert_one(_document(sid, None))
    db["ingestion_jobs"].insert_many([_job(sid, BOB, "flagged_duplicate", 0), _job(sid, ALICE, "completed", 1)])
    assert documents.mongodb_source_owner(sid) == ALICE


def test_a_duplicate_upload_alone_proves_nothing(db) -> None:
    sid = str(uuid4())
    db["documents"].insert_one(_document(sid, None))
    db["ingestion_jobs"].insert_one(_job(sid, BOB, "flagged_duplicate", 1))
    assert documents.mongodb_source_owner(sid) is None
    assert documents.mongodb_source_owner(uuid4()) is None


def test_the_same_book_of_another_user_is_not_a_duplicate(db) -> None:
    sid = str(uuid4())
    db["documents"].insert_one(_document(sid, ALICE))
    assert documents.mongodb_find_document_by_content_hash("same-bytes", BOB) is None
    for owner in (ALICE, None):
        found = documents.mongodb_find_document_by_content_hash("same-bytes", owner)
        assert found is not None and str(found.source_id) == sid
