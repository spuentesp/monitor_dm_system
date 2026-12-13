"""How each registered embedding model is called, and how wide its vectors are.

An embedding model is identified by ``(provider, model)``. Everything that
depends on that identity lives here, so the embedder, the health probe and the
vector index cannot disagree about it:

- the name LiteLLM routes on,
- the credentials and endpoint,
- the vector dimension, which is measured, never assumed.
"""

from __future__ import annotations

import re
from typing import Any

from monitor_data.schemas.llm_config import provider_api_key_from_env

# LiteLLM prefix per provider whose rows store the bare model name.
_LITELLM_PREFIX = {"ollama": "ollama", "google_ai_studio": "gemini"}


def embedding_call_kwargs(*, provider: str, model: str, api_key: str = "", base_url: str = "") -> dict[str, Any]:
    """LiteLLM arguments that reach this embedding model (without ``input``)."""
    prefix = _LITELLM_PREFIX.get(provider)
    name = f"{prefix}/{model}" if prefix and "/" not in model else model
    kwargs: dict[str, Any] = {"model": name}
    key = api_key or provider_api_key_from_env(provider)
    if key:
        kwargs["api_key"] = key
    # Gemini embeddings use Google's own API. The base URL on a Google row is
    # the OpenAI-compatible chat endpoint, which does not serve that API.
    if base_url and provider != "google_ai_studio":
        kwargs["api_base"] = base_url
    return kwargs


def embedding_model_key(provider: str, model: str) -> str:
    """Stable identity of an embedding model, usable in a collection name.

    ``nomic-embed-text``, ``nomic-embed-text:latest`` and
    ``ollama/nomic-embed-text`` are one model, so they share one key.
    """
    prefix = _LITELLM_PREFIX.get(provider, provider)
    bare = model.removeprefix(f"{prefix}/").removesuffix(":latest")
    return re.sub(r"[^a-z0-9]+", "-", f"{prefix}-{bare}".lower()).strip("-")


def same_embedding_model(recorded: str, *, provider: str, model: str) -> bool:
    """Whether a recorded model name means the model ``(provider, model)``."""
    return embedding_model_key(provider, recorded) == embedding_model_key(provider, model)


__all__ = [
    "embedding_call_kwargs",
    "embedding_model_key",
    "same_embedding_model",
]
