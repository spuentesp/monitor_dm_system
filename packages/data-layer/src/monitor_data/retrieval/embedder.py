"""The single Embedder.

This module is the *only* place in the system that calls
``litellm.aembedding``. The pair registry pins the model + provider;
this class reads the api_key + base_url from the live ``llm_providers``
row whose role is 'embedding' and calls litellm.

Fail-loud: a provider error or empty response raises
:class:`EmbedderProviderError` — never fakes a vector. The only paths
that can recover are the caller's (decide to not embed, surface an
operational alert).
"""

from __future__ import annotations

import logging
from typing import Any

import litellm

from monitor_data.db.postgres import PostgresClient
from monitor_data.llm.provider_semaphore import get_provider_semaphore_registry
from monitor_data.usage import (
    enforce_owner_quota_async,
    estimate_text_tokens,
    record_model_usage_async,
    tokens_from_response,
)

from .embedding_health import EmbeddingHealthChecker, EmbeddingHealthStatus, embedding_health_checker_for
from .embedding_models import embedding_call_kwargs
from .errors import EmbedderProviderError
from .pairs import ModelPair


async def _account_embedding(resp: Any, inputs: list[str]) -> None:
    """Record one embedding call against the acting owner's daily usage."""
    tokens = tokens_from_response(resp)
    total = (tokens[0] + tokens[1]) if tokens else estimate_text_tokens("".join(inputs))
    await record_model_usage_async(tokens=total, calls=1)


logger = logging.getLogger(__name__)


class Embedder:
    """The single embedding client for the retrieval layer.

    The constructor takes the active ``ModelPair`` + a Postgres client;
    the pair pins ``embedding_model`` + ``embedding_provider``, and the
    live ``llm_providers`` row for role='embedding' provides the
    ``api_key`` and ``base_url`` (which the pair deliberately does not
    store — credentials are env-managed).
    """

    def __init__(
        self,
        pair: ModelPair,
        pg: PostgresClient | None = None,
        *,
        preflight_enabled: bool = True,
    ) -> None:
        self._pair = pair
        self._pg = pg
        # ``preflight_enabled`` lets hermetic unit tests bypass the live
        # Ollama registry probe. Production paths leave it True — the
        # whole point of this class is fail-loud at the 0th embed call.
        self._preflight_enabled = preflight_enabled

    async def _client(self) -> PostgresClient:
        if self._pg is not None:
            return self._pg
        return PostgresClient()

    def _is_pair_model(self, row: dict[str, Any]) -> bool:
        return (row.get("provider"), row.get("model")) == (self._pair.embedding_provider, self._pair.embedding_model)

    async def _live_creds(self) -> tuple[str, str]:
        """Read the api_key + base_url for the pair's embedding role
        from the live ``llm_providers`` row.

        The pair contract ensures this row exists; if it doesn't, we
        fail loud with a clear message.
        """
        client = await self._client()
        try:
            row = await client.provider_get_by_role("embedding")
            if row is not None and not self._is_pair_model(row):
                # The pair's model is the one registered for the chat model,
                # which need not be the default embedding row.
                rows = await client.provider_list_by_role("embedding")
                row = next((r for r in rows if self._is_pair_model(r)), row)
        finally:
            if self._pg is None:
                await client.close()
        if row is None:
            raise EmbedderProviderError(
                f"no llm_providers row for role='embedding' — the pair "
                f"requires one (pair.embedding_model={self._pair.embedding_model!r}, "
                f"pair.embedding_provider={self._pair.embedding_provider!r})."
            )
        if row.get("model") != self._pair.embedding_model:
            raise EmbedderProviderError(
                f"live llm_providers role='embedding' model={row.get('model')!r} "
                f"does not match active pair.embedding_model="
                f"{self._pair.embedding_model!r}. The pair contract "
                f"was broken — the live row was changed without "
                f"updating the pair."
            )
        if row.get("provider") != self._pair.embedding_provider:
            raise EmbedderProviderError(
                f"live llm_providers role='embedding' provider="
                f"{row.get('provider')!r} does not match active pair."
                f"embedding_provider={self._pair.embedding_provider!r}."
            )
        return row.get("api_key", "") or "", row.get("base_url", "") or ""

    async def _build_kwargs(self, inputs: list[str]) -> dict[str, Any]:
        api_key, base_url = await self._live_creds()
        kwargs = embedding_call_kwargs(
            provider=self._pair.embedding_provider,
            model=self._pair.embedding_model,
            api_key=api_key,
            base_url=base_url,
        )
        kwargs["input"] = inputs
        return kwargs

    async def embed(self, text: str) -> list[float]:
        """Embed a single text. Fail-loud on provider error or empty response."""
        await self._preflight()
        kwargs = await self._build_kwargs([text])
        sem = get_provider_semaphore_registry().get(self._pair.embedding_provider)
        await enforce_owner_quota_async()
        async with sem:
            try:
                resp = await litellm.aembedding(**kwargs)
            except Exception as exc:
                raise EmbedderProviderError(
                    f"litellm.aembedding failed for {self._pair.embedding_model!r}: {exc}"
                ) from exc
        await _account_embedding(resp, [text])
        data = resp.data or []
        if not data or not (data[0].get("embedding") or []):
            raise EmbedderProviderError(f"embedding model {self._pair.embedding_model!r} returned an empty vector.")
        return list(data[0]["embedding"])

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts. Fail-loud on provider error or empty response."""
        if not texts:
            return []
        await self._preflight()
        kwargs = await self._build_kwargs(texts)
        sem = get_provider_semaphore_registry().get(self._pair.embedding_provider)
        await enforce_owner_quota_async()
        async with sem:
            try:
                resp = await litellm.aembedding(**kwargs)
            except Exception as exc:
                raise EmbedderProviderError(
                    f"litellm.aembedding failed for {self._pair.embedding_model!r}: {exc}"
                ) from exc
        await _account_embedding(resp, texts)
        out: list[list[float]] = []
        for i, item in enumerate(resp.data or []):
            vec = item.get("embedding") or []
            if not vec:
                raise EmbedderProviderError(
                    f"embedding model {self._pair.embedding_model!r} returned an empty vector at index {i}."
                )
            out.append(list(vec))
        return out

    async def _preflight(self) -> None:
        """Verify the embedding model is live before the real call.

        Runs once per process (cached at module level). On miss, raises
        :class:`EmbeddingModelMissingError` so the ingest pipeline can
        mark the job ``failed`` with ``last_error.category=
        embedding_preflight_failed`` at the 0th embed instead of timing
        out at chunk 120.
        """
        if not self._preflight_enabled:
            return
        await (await self._health_checker()).assert_live()

    async def _health_checker(self) -> EmbeddingHealthChecker:
        api_key, base_url = await self._live_creds()
        return embedding_health_checker_for(self._pair, base_url=base_url, api_key=api_key)

    async def health(self, *, force: bool = False) -> EmbeddingHealthStatus:
        """Whether the pair's embedding model answers, from cache unless ``force``."""
        return await (await self._health_checker()).verify(force=force)


async def measure_embedding_dimension(row: dict[str, Any]) -> int:
    """Embed one word with the model in ``row`` and return the vector length."""
    kwargs = embedding_call_kwargs(
        provider=str(row["provider"]),
        model=str(row["model"]),
        api_key=row.get("api_key") or "",
        base_url=row.get("base_url") or "",
    )
    try:
        resp = await litellm.aembedding(input=["dimension"], **kwargs)
    except Exception as exc:
        raise EmbedderProviderError(
            f"could not measure the vector dimension of embedding model {row['model']!r} ({row['provider']}): {exc}"
        ) from exc
    data = resp.data or []
    vector = data[0].get("embedding") if data else None
    if not vector:
        raise EmbedderProviderError(f"embedding model {row['model']!r} returned an empty vector.")
    return len(vector)


__all__ = ["Embedder", "measure_embedding_dimension"]
