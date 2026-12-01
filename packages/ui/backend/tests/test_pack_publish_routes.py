"""Tests for the pack publish endpoint and public gallery route (Phase 5).
Hermetic — the data-layer tools are patched."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from monitor_ui.routers import pack_library

pytestmark = pytest.mark.usefixtures("local_auth_mode")


PACK_ID = str(uuid4())


@pytest.mark.asyncio
async def test_publish_endpoint_returns_report_and_pack():
    report = {"publishable": True, "overall_score": 0.9, "reasons": []}
    with (
        patch.object(
            pack_library, "mongodb_publish_knowledge_pack", return_value={"report": report, "pack": MagicMock_pack()}
        ) as pub,
        patch.object(pack_library, "_pack_to_dict", return_value={"pack_id": PACK_ID, "status": "published"}),
    ):
        out = await pack_library.publish_pack(PACK_ID)
    assert out["report"]["publishable"] is True
    assert out["pack"]["status"] == "published"
    pub.assert_called_once()


@pytest.mark.asyncio
async def test_publish_endpoint_422_when_gate_fails():
    with (
        patch.object(
            pack_library,
            "mongodb_publish_knowledge_pack",
            side_effect=ValueError("Pack not publishable: pack status is pending"),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await pack_library.publish_pack(PACK_ID)
    assert exc_info.value.status_code == 422
    assert "not publishable" in exc_info.value.detail


def test_public_pack_gallery_route_is_retired():
    """MP-10 plan D6: the old public pack gallery returned full pack contents
    (incl. summaries of ingested text) to every signed-in user; the
    marketplace replaces it with sanitized listings."""
    paths = {r.path for r in pack_library.router.routes}
    assert "/packs/public" not in paths


def MagicMock_pack():
    from unittest.mock import MagicMock

    return MagicMock()
