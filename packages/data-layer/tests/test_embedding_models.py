"""How an embedding model is called and identified (SYS-4, DL-10)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from monitor_data.retrieval.embedder import measure_embedding_dimension
from monitor_data.retrieval.embedding_health import EmbeddingHealthChecker
from monitor_data.retrieval.embedding_models import embedding_call_kwargs, embedding_model_key
from monitor_data.retrieval.errors import EmbedderProviderError


def test_gemini_uses_its_own_route_and_key(monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "from-env")
    chat_endpoint = "https://generativelanguage.googleapis.com/v1beta/openai/"
    kwargs = embedding_call_kwargs(provider="google_ai_studio", model="gemini-embedding-001", base_url=chat_endpoint)
    assert kwargs == {"model": "gemini/gemini-embedding-001", "api_key": "from-env"}


def test_row_key_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "from-env")
    kwargs = embedding_call_kwargs(provider="openai", model="text-embedding-3-small", api_key="row")
    assert kwargs == {"model": "text-embedding-3-small", "api_key": "row"}


def test_spellings_of_one_model_share_a_key():
    names = ["nomic-embed-text", "nomic-embed-text:latest", "ollama/nomic-embed-text"]
    assert {embedding_model_key("ollama", n) for n in names} == {"ollama-nomic-embed-text"}


def test_same_model_name_from_two_providers_is_two_models():
    assert embedding_model_key("openai", "m") != embedding_model_key("azure_openai", "m")


@pytest.mark.asyncio
async def test_dimension_is_the_length_of_a_real_vector():
    with patch("litellm.aembedding", new=AsyncMock(return_value=MagicMock(data=[{"embedding": [0.1] * 3072}]))):
        assert await measure_embedding_dimension({"provider": "google_ai_studio", "model": "g"}) == 3072


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [RuntimeError("down"), MagicMock(data=[])])
async def test_unmeasurable_dimension_raises(answer):
    call = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
    with patch("litellm.aembedding", new=call), pytest.raises(EmbedderProviderError):
        await measure_embedding_dimension({"provider": "openai", "model": "m"})


@pytest.mark.asyncio
async def test_health_probe_accepts_gemini_and_sends_its_key():
    checker = EmbeddingHealthChecker(
        model="gemini-embedding-001", provider="google_ai_studio", base_url="", api_key="k", expected_dim=3
    )
    call = AsyncMock(return_value=MagicMock(data=[{"embedding": [0.1] * 3}]))
    with patch("litellm.aembedding", new=call):
        assert (await checker.verify()).healthy
    assert call.await_args.kwargs["api_key"] == "k"
    assert call.await_args.kwargs["model"] == "gemini/gemini-embedding-001"
