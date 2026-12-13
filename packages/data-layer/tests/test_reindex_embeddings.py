"""Filling one embedding model's index from another's (SYS-4, DL-10)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from qdrant_client.models import PointStruct

from monitor_data.db import embedding_index
from monitor_data.db.embedding_index import ActiveEmbedding, PhysicalName, RoutedQdrantClient
from monitor_data.db.qdrant import QdrantClient

SCRIPT = Path(__file__).parents[3] / "scripts" / "reindex_embeddings.py"
OLD = ActiveEmbedding("ollama", "nomic-embed-text", 4)
NEW = ActiveEmbedding("google_ai_studio", "gemini-embedding-001", 6)
IN_PAYLOAD, IN_MONGO, GONE = (f"00000000-0000-0000-0000-00000000000{i}" for i in (1, 2, 3))


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("reindex_embeddings", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def active(monkeypatch):
    state = SimpleNamespace(model=OLD)

    async def _active():
        return state.model

    monkeypatch.setattr(embedding_index, "active_embedding", _active)
    monkeypatch.setattr("monitor_data.db.qdrant.active_embedding", _active)
    embedding_index.reset_embedding_index_cache()
    yield state
    embedding_index.reset_embedding_index_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_memories_are_embedded_again_and_the_source_is_kept(script, active, monkeypatch, dry_run):
    qdrant = QdrantClient(url="http://unused")
    client = qdrant._client = RoutedQdrantClient(":memory:")
    await qdrant.ensure_collection("memories")
    payloads = {IN_PAYLOAD: {"text": "in payload"}, IN_MONGO: {"entity_id": "e"}, GONE: {"entity_id": "e"}}
    await client.upsert(
        "memories", points=[PointStruct(id=i, vector=[0.5] * 4, payload=p) for i, p in payloads.items()]
    )
    monkeypatch.setattr(script, "_memory_texts", lambda ids: {IN_MONGO: "in mongo"})
    service = SimpleNamespace(embed_docs=AsyncMock(side_effect=lambda texts: [[0.5] * 6 for _ in texts]))

    active.model = NEW
    result = await script._reindex_one(service, qdrant, "memories", source=None, dry_run=dry_run, batch_size=10)

    assert (result["total"], result["no_text"], result["reindexed"]) == (3, 1, 0 if dry_run else 2)
    assert (await client.count(PhysicalName("memories__ollama-nomic-embed-text"))).count == 3
    if dry_run:
        service.embed_docs.assert_not_awaited()
        return
    assert sorted(service.embed_docs.await_args.args[0]) == ["in mongo", "in payload"]
    copied, _ = await client.scroll("memories", with_payload=True)
    # The payload is copied as it was: memory text stays in MongoDB only.
    assert {str(p.id): p.payload for p in copied} == {k: payloads[k] for k in (IN_PAYLOAD, IN_MONGO)}
