"""Each embedding model has its own vector index (DL-10).

These run on a real in-process Qdrant, so the names, sizes and searches are the
ones production would get.
"""

from __future__ import annotations

import inspect
import json

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, FieldCondition, Filter, MatchValue, PointStruct, VectorParams

from monitor_data.db import embedding_index
from monitor_data.db.embedding_index import ActiveEmbedding, PhysicalName, RoutedQdrantClient
from monitor_data.db.qdrant import QdrantClient

NOMIC = ActiveEmbedding("ollama", "nomic-embed-text:latest", 4)
GEMINI = ActiveEmbedding("google_ai_studio", "gemini-embedding-001", 6)
SAME_WIDTH = ActiveEmbedding("openai", "other-model", 4)
ID = "00000000-0000-0000-0000-000000000001"


class Store:
    """The active model and the recorded owners, in place of Postgres."""

    def __init__(self) -> None:
        self.active = NOMIC
        self.config: dict[str, str] = {}


@pytest.fixture
def store(monkeypatch):
    state = Store()

    class FakePostgres:
        async def config_get(self, key):
            return state.config.get(key)

        async def config_set(self, key, value):
            state.config[key] = value

        async def close(self):
            pass

    async def _active():
        return state.active

    monkeypatch.setattr("monitor_data.db.postgres.PostgresClient", FakePostgres)
    monkeypatch.setattr(embedding_index, "active_embedding", _active)
    monkeypatch.setattr("monitor_data.db.qdrant.active_embedding", _active)
    embedding_index.reset_embedding_index_cache()
    yield state
    embedding_index.reset_embedding_index_cache()


@pytest.fixture
def qdrant(store):
    wrapper = QdrantClient(url="http://unused")
    wrapper._client = RoutedQdrantClient(":memory:")
    return wrapper


async def _write(qdrant, dimension: int, text: str, point_id: str = ID) -> None:
    await qdrant.ensure_collection("snippets")
    await qdrant.get_client().upsert(
        collection_name="snippets",
        points=[PointStruct(id=point_id, vector=[0.5] * dimension, payload={"text": text, "source_id": "s"})],
    )


async def _texts(qdrant, dimension: int) -> list[str]:
    found = await qdrant.get_client().query_points("snippets", query=[0.5] * dimension)
    return [p.payload["text"] for p in found.points]


async def _legacy_collection(qdrant, dimension: int = 4) -> None:
    client = qdrant.get_client()
    name = PhysicalName("snippets")
    await client.create_collection(name, vectors_config=VectorParams(size=dimension, distance=Distance.COSINE))
    await client.upsert(name, points=[PointStruct(id=ID, vector=[0.5] * dimension, payload={"text": "legacy"})])


@pytest.mark.asyncio
async def test_two_models_never_share_vectors(store, qdrant):
    await _write(qdrant, 4, "from nomic")
    store.active = GEMINI
    await _write(qdrant, 6, "from gemini")

    assert await _texts(qdrant, 6) == ["from gemini"]
    store.active = NOMIC
    assert await _texts(qdrant, 4) == ["from nomic"]
    names = {c.name for c in (await qdrant.get_client().get_collections()).collections}
    assert names == {"snippets__ollama-nomic-embed-text", "snippets__gemini-gemini-embedding-001"}


@pytest.mark.asyncio
async def test_models_of_the_same_width_are_separate_too(store, qdrant):
    """A width check alone missed this: the vectors fit, and mean nothing."""
    await _write(qdrant, 4, "from nomic")
    store.active = SAME_WIDTH
    await qdrant.ensure_collection("snippets")
    assert await _texts(qdrant, 4) == []


@pytest.mark.asyncio
async def test_delete_reaches_every_models_index(store, qdrant):
    await _write(qdrant, 4, "from nomic")
    store.active = GEMINI
    await _write(qdrant, 6, "from gemini")

    by_source = Filter(must=[FieldCondition(key="source_id", match=MatchValue(value="s"))])
    await qdrant.get_client().delete(collection_name="snippets", points_selector=by_source)

    assert await _texts(qdrant, 6) == []
    store.active = NOMIC
    assert await _texts(qdrant, 4) == []


@pytest.mark.asyncio
async def test_old_collection_keeps_serving_the_model_that_built_it(store, qdrant):
    # The recorded spelling differs from the active one; the model is the same.
    store.config["retrieval_meta:snippets"] = json.dumps({"model": "ollama/nomic-embed-text", "dimension": 4})
    await _legacy_collection(qdrant)
    assert await _texts(qdrant, 4) == ["legacy"]

    store.active = SAME_WIDTH
    await qdrant.ensure_collection("snippets")
    assert await _texts(qdrant, 4) == []


@pytest.mark.asyncio
async def test_old_collection_without_a_record_gets_the_active_model_as_owner(store, qdrant):
    await _legacy_collection(qdrant)
    assert await _texts(qdrant, 4) == ["legacy"]
    assert json.loads(store.config["retrieval_meta:snippets"])["model"] == NOMIC.model

    store.active = SAME_WIDTH
    await qdrant.ensure_collection("snippets")
    assert await _texts(qdrant, 4) == []


@pytest.mark.asyncio
async def test_old_collection_of_another_width_is_left_alone(store, qdrant):
    await _legacy_collection(qdrant)
    store.active = GEMINI
    await _write(qdrant, 6, "from gemini")
    assert await _texts(qdrant, 6) == ["from gemini"]
    assert store.config == {}


def test_every_call_that_names_a_collection_is_translated():
    for name, method in inspect.getmembers(AsyncQdrantClient, inspect.iscoroutinefunction):
        first = next(iter(list(inspect.signature(method).parameters)[1:]), None)
        if not name.startswith("_") and first == "collection_name":
            assert name in vars(RoutedQdrantClient), name
