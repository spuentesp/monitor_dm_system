"""One vector index per embedding model.

Callers name a logical collection (``snippets``, ``memories`` …). Vectors from
different embedding models cannot be compared, so each model has its own
physical collection, and :class:`RoutedQdrantClient` translates the name. It is
the only place that does: no caller can reach another model's vectors.

Physical names are ``<logical>__<provider>-<model>``. A collection built before
this scheme has the bare logical name. It keeps serving the model that built
it, and no other.

Deletes are the exception: they run on every model's collection. Otherwise a
deleted source would come back when its model is selected again.
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
from collections.abc import Callable
from typing import Any, NamedTuple

from qdrant_client import AsyncQdrantClient

logger = logging.getLogger(__name__)

META_KEY_PREFIX = "retrieval_meta:"
_SEPARATOR = "__"


class PhysicalName(str):
    """A collection name that is already physical and must not be translated."""

    __slots__ = ()


class ActiveEmbedding(NamedTuple):
    provider: str
    model: str
    dimension: int


_physical_names: dict[tuple[str, ActiveEmbedding], PhysicalName] = {}


def reset_embedding_index_cache() -> None:
    """Forget resolved names (after a provider change, and in tests)."""
    _physical_names.clear()


async def active_embedding() -> ActiveEmbedding:
    """The embedding model registered for the active chat model."""
    from monitor_data.retrieval import default_retrieval_service

    return await default_retrieval_service().active_embedding()


async def physical_collection(logical: str, client: Any) -> PhysicalName:
    """The collection that holds ``logical`` for the active embedding model."""
    from monitor_data.retrieval.embedding_models import embedding_model_key

    active = await active_embedding()
    cached = _physical_names.get((logical, active))
    if cached is not None:
        return cached
    if await _owns_unsuffixed(logical, active, client):
        name = PhysicalName(logical)
    else:
        name = PhysicalName(f"{logical}{_SEPARATOR}{embedding_model_key(active.provider, active.model)}")
    _physical_names[(logical, active)] = name
    return name


async def collection_variants(logical: str, client: Any) -> list[PhysicalName]:
    """Every existing physical collection of ``logical``, for all models."""
    names = [c.name for c in (await client.get_collections()).collections]
    return [PhysicalName(n) for n in names if n == logical or n.startswith(f"{logical}{_SEPARATOR}")]


async def _owns_unsuffixed(logical: str, active: ActiveEmbedding, client: Any) -> bool:
    """Whether the pre-scheme collection ``logical`` was built by ``active``."""
    from monitor_data.db.postgres import PostgresClient
    from monitor_data.retrieval.embedding_models import same_embedding_model

    bare = PhysicalName(logical)
    if not await client.collection_exists(bare):
        return False
    info = await client.get_collection(bare)
    if getattr(info.config.params.vectors, "size", None) != active.dimension:
        return False

    pg = PostgresClient()
    try:
        raw = await pg.config_get(f"{META_KEY_PREFIX}{logical}")
        if raw:
            return same_embedding_model(
                str(json.loads(raw).get("model") or ""), provider=active.provider, model=active.model
            )
        # No model was recorded. The active one has been reading and writing
        # this collection, so record it as the owner: a later model of the same
        # width then gets its own collection instead of mixing into this one.
        logger.warning(
            "qdrant: collection '%s' has no recorded embedding model; recording the active one, '%s'.",
            logical,
            active.model,
        )
        await pg.config_set(
            f"{META_KEY_PREFIX}{logical}", json.dumps({"model": active.model, "dimension": active.dimension})
        )
        return True
    finally:
        await pg.close()


def _routed(method: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(method)
    async def call(self: RoutedQdrantClient, collection_name: str, *args: Any, **kwargs: Any) -> Any:
        return await method(self, await self.physical_name(collection_name), *args, **kwargs)

    return call


class RoutedQdrantClient(AsyncQdrantClient):
    """Async Qdrant client that takes logical collection names."""

    async def physical_name(self, name: str) -> str:
        from monitor_data.db.qdrant import COLLECTION_CONFIGS

        if isinstance(name, PhysicalName) or name not in COLLECTION_CONFIGS:
            return name
        return await physical_collection(name, self)

    async def delete(self, collection_name: str, *args: Any, **kwargs: Any) -> Any:
        """Delete points from every model's collection of ``collection_name``."""
        from monitor_data.db.qdrant import COLLECTION_CONFIGS

        if isinstance(collection_name, PhysicalName) or collection_name not in COLLECTION_CONFIGS:
            return await super().delete(collection_name, *args, **kwargs)
        result = None
        for name in await collection_variants(collection_name, self):
            result = await super().delete(name, *args, **kwargs)
        return result


# Translate the name in every other coroutine that takes a collection, so a
# method nobody uses today cannot become an untranslated path tomorrow.
for _name, _method in inspect.getmembers(AsyncQdrantClient, inspect.iscoroutinefunction):
    if _name in vars(RoutedQdrantClient) or _name.startswith("_"):
        continue
    if next(iter(list(inspect.signature(_method).parameters)[1:]), None) == "collection_name":
        setattr(RoutedQdrantClient, _name, _routed(_method))
