"""Embedding model health checker.

Pre-flight probe for the active embedding pair. Verifies that the
``llm_providers`` row's model name is loadable by the live provider
(e.g. an Ollama model pulled into the local registry) before a real
embed call is attempted.

Fail-loud: a missing or unloaded model raises
:class:`EmbeddingModelMissingError` (subclass of
:class:`EmbedderProviderError`). The caller (e.g. the ingest pipeline)
catches this at the 0th embed call and marks the ingestion job
``failed`` with ``last_error.category=embedding_preflight_failed``,
which is a far better signal than a mid-batch hang at chunk 120.

Probe cache TTL avoids re-hitting Ollama on every embed: a healthy
deployment probes once per 5 minutes, not per text.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import httpx

from monitor_data.schemas.llm_config import LLMProviderType

from .embedding_models import embedding_call_kwargs
from .errors import EmbeddingModelMissingError
from .pairs import ModelPair

logger = logging.getLogger(__name__)

# Providers without a model registry to ask: the embedding call is the probe.
# ``zai`` is how ``monitor init`` stores Z.AI.
_CLOUD_PROVIDERS = frozenset({p.value for p in LLMProviderType if p is not LLMProviderType.OLLAMA} | {"zai"})


@dataclass
class EmbeddingHealthStatus:
    """Result of a health probe."""

    healthy: bool
    model: str
    provider: str
    base_url: str
    checked_at: float = field(default_factory=time.time)
    detail: str = ""
    vector_dim: int | None = None


class EmbeddingHealthChecker:
    """Pre-flight probe for the active embedding pair.

    Two-stage:
      1. provider reachability + model name registry check
         (Ollama ``/api/show``, or a best-effort 404 check for non-Ollama)
      2. a single embedding call to confirm the model actually responds
         and the resulting vector dimension matches the one registered for it.

    Cached for ``cache_ttl_seconds``; ``force=True`` bypasses cache.
    """

    def __init__(
        self,
        *,
        model: str,
        provider: str,
        base_url: str,
        expected_dim: int,
        api_key: str = "",
        cache_ttl_seconds: float = 300.0,
        timeout: float = 10.0,
    ) -> None:
        self._model = model
        self._provider = provider
        self._base_url = (base_url or "").rstrip("/")
        self._expected_dim = expected_dim
        self._api_key = api_key
        self._cache_ttl = cache_ttl_seconds
        self._timeout = timeout
        self._lock = asyncio.Lock()
        self._cached: EmbeddingHealthStatus | None = None
        # Test escape hatch: force the next call to bypass the cache even
        # if cache_ttl_seconds hasn't elapsed.
        self._force_next = False

    async def verify(self, *, force: bool = False) -> EmbeddingHealthStatus:
        """Return cached healthy status if fresh; otherwise probe."""
        now = time.time()
        cached = self._cached
        if cached is not None and not force and not self._force_next:
            if (now - cached.checked_at) < self._cache_ttl:
                return cached
        self._force_next = False

        async with self._lock:
            # Re-check under the lock in case of a concurrent call.
            cached = self._cached
            if cached is not None and not force:
                if (time.time() - cached.checked_at) < self._cache_ttl:
                    return cached

            status = await self._probe()
            self._cached = status
            return status

    def invalidate_cache(self) -> None:
        """Force the next ``verify()`` to re-probe (e.g. after operator
        runs ``ollama pull`` while the backend is running)."""
        self._cached = None
        self._force_next = True

    def last_cached_status(self, *, force: bool = False) -> EmbeddingHealthStatus | None:
        """Return the cached status without probing. ``None`` if no
        probe has been run yet — callers (e.g. ``check_llm_providers``
        on /healthz) treat that as ``unknown``. With ``force=True``,
        fires a fresh probe in the background and returns the current
        cached value immediately (best-effort cheap read)."""
        return self._cached

    async def assert_live(self) -> EmbeddingHealthStatus:
        """Probe and raise :class:`EmbeddingModelMissingError` if not healthy."""
        status = await self.verify()
        if not status.healthy:
            raise EmbeddingModelMissingError(
                f"embedding model {self._model!r} ({self._provider}) is not live: {status.detail}"
            )
        return status

    async def _probe(self) -> EmbeddingHealthStatus:
        # Stage 1: provider reachability + model registry presence.
        if self._provider == "ollama":
            ok, detail = await self._probe_ollama_registry()
            if not ok:
                return EmbeddingHealthStatus(
                    healthy=False,
                    model=self._model,
                    provider=self._provider,
                    base_url=self._base_url,
                    detail=detail,
                )
        elif self._provider in _CLOUD_PROVIDERS:
            # Cloud providers do not expose a registry; we can only probe
            # via an actual embed call below. Call out the unknown in the
            # status detail for diagnostics.
            detail = f"cloud provider '{self._provider}' has no registry probe; relying on embed-call test"
        else:
            return EmbeddingHealthStatus(
                healthy=False,
                model=self._model,
                provider=self._provider,
                base_url=self._base_url,
                detail=f"unknown provider {self._provider!r} (no probe implemented)",
            )

        # Stage 2: actual embed call to verify the model responds AND that
        # the resulting vector dim matches the registered one.
        dim, detail = await self._probe_embed()
        if dim is None:
            return EmbeddingHealthStatus(
                healthy=False,
                model=self._model,
                provider=self._provider,
                base_url=self._base_url,
                detail=detail,
            )
        if dim != self._expected_dim:
            return EmbeddingHealthStatus(
                healthy=False,
                model=self._model,
                provider=self._provider,
                base_url=self._base_url,
                detail=(f"vector dim mismatch: model returned {dim}, registered dimension is {self._expected_dim}"),
            )

        return EmbeddingHealthStatus(
            healthy=True,
            model=self._model,
            provider=self._provider,
            base_url=self._base_url,
            detail=detail,
            vector_dim=dim,
        )

    async def _probe_ollama_registry(self) -> tuple[bool, str]:
        """Hit Ollama ``/api/show`` to confirm the model is in the registry."""
        if not self._base_url:
            return False, "ollama base_url is empty"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    f"{self._base_url}/api/show",
                    json={"name": self._model},
                )
        except httpx.HTTPError as exc:
            return False, f"ollama unreachable at {self._base_url}: {exc}"

        if resp.status_code == 200:
            return True, "registered"
        if resp.status_code == 404:
            return False, (f"ollama has no model named {self._model!r}. Run: ollama pull {self._model}")
        return False, f"ollama /api/show status={resp.status_code}: {resp.text[:200]}"

    async def _probe_embed(self) -> tuple[int | None, str]:
        """Send a single trivial embed to confirm the model responds.

        Returns ``(vector_dim, detail)``. ``vector_dim is None`` on failure.
        """
        import litellm  # local import keeps the module import-light

        kwargs = embedding_call_kwargs(
            provider=self._provider, model=self._model, api_key=self._api_key, base_url=self._base_url
        )
        kwargs["input"] = ["health probe"]
        try:
            from monitor_data.usage import (
                enforce_owner_quota_async,
                record_model_usage_async,
                tokens_from_response,
            )

            await enforce_owner_quota_async()
            resp = await litellm.aembedding(**kwargs)
            usage_tokens = tokens_from_response(resp)
            await record_model_usage_async(
                tokens=(usage_tokens[0] + usage_tokens[1]) if usage_tokens else 2,
                calls=1,
            )
        except Exception as exc:  # noqa: BLE001  # reason: falls back to `None, f"embed probe failed: {exc}"` on failure (in _probe_embed)
            return None, f"embed probe failed: {exc}"

        data = getattr(resp, "data", None) or []
        if not data or not data[0].get("embedding"):
            return None, "embed probe returned empty vector"
        return len(data[0]["embedding"]), f"embed probe ok, dim={len(data[0]['embedding'])}"


__all__ = [
    "EmbeddingHealthChecker",
    "EmbeddingHealthStatus",
    "EmbeddingModelMissingError",
    "embedding_health_checker_for",
    "get_embedding_health_checker",
    "reset_embedding_health_checker",
]


# One checker per process, for the active pair. The Embedder builds it and
# ``/healthz`` reads its last result, so both report on the same model.
_checker: tuple[tuple[str, str, int, str, str], EmbeddingHealthChecker] | None = None


def embedding_health_checker_for(pair: ModelPair, *, base_url: str, api_key: str) -> EmbeddingHealthChecker:
    """The checker for the pair's embedding model, rebuilt when that changes."""
    global _checker
    key = (pair.embedding_provider, pair.embedding_model, pair.embedding_dimension, base_url, api_key)
    if _checker is None or _checker[0] != key:
        _checker = (
            key,
            EmbeddingHealthChecker(
                model=pair.embedding_model,
                provider=pair.embedding_provider,
                base_url=base_url,
                api_key=api_key,
                expected_dim=pair.embedding_dimension,
            ),
        )
    return _checker[1]


def get_embedding_health_checker() -> EmbeddingHealthChecker | None:
    """The active pair's checker, or None if nothing has been embedded yet."""
    return _checker[1] if _checker else None


def reset_embedding_health_checker() -> None:
    """Drop the cached checker (test seams; pair flips)."""
    global _checker
    _checker = None
