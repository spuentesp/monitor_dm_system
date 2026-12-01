"""Read-only API for the append-only ChangeLog audit trail (Q-10).

Surfaces what CanonKeeper has committed to canon so a GM can audit the
history of canonical changes. The log is written by CanonKeeper; this
router never mutates it.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from monitor_data.schemas.change_log import (
    ChangeLogFilter,
    ChangeLogListResponse,
    ChangeSubjectType,
    ChangeType,
)
from monitor_data.tools.mongodb_tools import mongodb_list_change_log
from monitor_ui.auth import require_admin
from monitor_ui.ownership import resource_route_guard

router = APIRouter(dependencies=[Depends(resource_route_guard)])


# Operator-only: change-log entries record a Neo4j node id, author and reason
# but no owner or universe, so a per-user view cannot be filtered before
# pagination. Until entries carry a universe_id, listing them to every signed-in
# user exposed all users' canon history (author and reason text included).
@router.get("/change-log", response_model=ChangeLogListResponse, dependencies=[Depends(require_admin)])
async def list_change_log(
    subject_type: ChangeSubjectType | None = None,
    subject_id: UUID | None = None,
    change_type: ChangeType | None = None,
    author: str | None = None,
    transaction_id: UUID | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
) -> ChangeLogListResponse:
    """Query the append-only canonical change log (newest first by default)."""
    try:
        return mongodb_list_change_log(
            ChangeLogFilter(
                subject_type=subject_type,
                subject_id=subject_id,
                change_type=change_type,
                author=author,
                transaction_id=transaction_id,
                since=since,
                until=until,
                limit=limit,
                offset=offset,
                sort_order=sort_order,
            )
        )
    except Exception as exc:
        raise HTTPException(503, f"Could not read change log: {exc}") from exc
