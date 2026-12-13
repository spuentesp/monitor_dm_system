import pytest
from unittest.mock import MagicMock, patch, AsyncMock
from fastapi.testclient import TestClient
from fastapi import FastAPI
import os

import monitor_ui.routers.llm_mgmt as llm_mgmt_module

from monitor_ui.routers.llm_mgmt import (
    router,
    _invalidate_llm_cache,
    _discover_ollama_model_sync,
    _resolve_model,
    _mask_key,
)

pytestmark = pytest.mark.usefixtures("local_auth_mode")


app = FastAPI()
app.include_router(router)
client = TestClient(app)


@pytest.fixture
def mock_postgres():
    postgres = AsyncMock()

    postgres.providers_list.return_value = [
        {
            "id": "provider-1",
            "name": "Anthropic",
            "provider": "anthropic",
            "model": "claude-sonnet-4-20250514",
            "api_key": "sk-ant-12345",
            "base_url": None,
            "status": "connected",
            "latency_ms": 120,
            "is_default": True,
            "role": "heavy",
        }
    ]

    postgres.provider_get.return_value = {
        "id": "provider-1",
        "name": "Anthropic",
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "api_key": "sk-ant-12345",
        "base_url": None,
        "status": "connected",
        "latency_ms": 120,
        "is_default": True,
        "role": "heavy",
    }

    postgres.node_assignments_list.return_value = [
        {"node_name": "node-1", "provider_id": "provider-1", "param_overrides": {}, "notes": "test node"}
    ]

    postgres.node_assignment_get.return_value = {
        "node_name": "node-1",
        "provider_id": "provider-1",
        "param_overrides": {"temperature": 0.5},
        "notes": "updated",
    }

    return postgres


def test_mask_key():
    """The API shows only the last 4 characters of a key (never the prefix)."""
    assert _mask_key(None) is None
    assert _mask_key("short") == "••••••••"
    masked = _mask_key("12345678901234567890")
    assert masked == "••••••••7890"
    assert "1234" not in masked
    assert "567890" not in masked


def test_resolve_model():
    assert _resolve_model("TEST_ENV_VAR", "existing-model", "fallback-model") == "existing-model"
    with patch.dict(os.environ, {"TEST_ENV_VAR": "env-model"}):
        assert _resolve_model("TEST_ENV_VAR", "", "fallback-model") == "env-model"
    assert _resolve_model("TEST_ENV_VAR", "", "fallback-model") == "fallback-model"


def test_discover_ollama_model_sync_success():
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"models": [{"name": "my-ollama-model"}]}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        assert _discover_ollama_model_sync("http://localhost:11434") == "my-ollama-model"


def test_discover_ollama_model_sync_fail():
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_urlopen.side_effect = Exception("Network error")
        assert _discover_ollama_model_sync("http://localhost:11434") == "qwen2.5:latest"


def test_invalidate_llm_cache():
    import sys

    mock_module = MagicMock()
    with patch.dict(sys.modules, {"monitor_agents.dspy_runtime": mock_module}):
        _invalidate_llm_cache()
        mock_module.clear_bg_registry_cache.assert_called_once()

    # Test suppression of exception
    with patch.dict(sys.modules, {"monitor_agents.dspy_runtime": None}):
        _invalidate_llm_cache()  # Should not raise


def test_list_providers_seed_full(mock_postgres):
    llm_mgmt_module._seeded = False
    env_vars = {
        "GITHUB_MODELS_TOKEN": "gh-token",
        "GOOGLE_API_KEY": "google-key",
        "ANTHROPIC_API_KEY": "ant-key",
        "OPENAI_API_KEY": "openai-key",
        "MINIMAX_TOKEN": "minimax-key",
        "Z_AI_TOKEN": "zai-key",
    }
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        with patch.dict(os.environ, env_vars):
            response = client.get("/providers")
            assert response.status_code == 200
            # should have hit the seeded logic


def test_list_providers_seed_with_existing_legacy(mock_postgres):
    llm_mgmt_module._seeded = False
    mock_postgres.providers_list.return_value = [
        {"id": "minimax-default", "name": "legacy", "provider": "minimax", "model": "m"},
        {"id": "zai-default", "name": "legacy", "provider": "z_ai", "model": "m"},
    ]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        with patch.dict(
            os.environ,
            {"MONITOR_AUTH_DISABLED": "true", "AUTH_COOKIE_SECURE": "false"},
            clear=True,
        ):
            from monitor_ui.config import get_settings

            get_settings.cache_clear()
            response = client.get("/providers")
            assert response.status_code == 200
            get_settings.cache_clear()


def test_list_providers_already_seeded(mock_postgres):
    llm_mgmt_module._seeded = True
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.get("/providers")
        assert response.status_code == 200


def _two_chat_rows(default_status, **over):
    base = {"api_key": "sk-x", "role": "standard", "base_url": None}
    return [
        {**base, "id": "a", "name": "Main", "provider": "openai", "model": "m1", "is_default": True}
        | {"status": default_status},
        {**base, "id": "b", "name": "Spare", "provider": "ollama", "model": "m2", "status": "connected"} | over,
    ]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        (_two_chat_rows("unconfigured"), {"a": "Spare (m2)", "b": None}),
        (_two_chat_rows("connected"), {"a": None, "b": None}),
        # A row the registry cannot read must not break the list that lets you fix it.
        (_two_chat_rows("unconfigured", provider="gone"), {"a": None, "b": None}),
    ],
)
def test_list_providers_says_who_replaces_an_unused_default(mock_postgres, rows, expected):
    llm_mgmt_module._seeded = True
    mock_postgres.providers_list.return_value = rows
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.get("/providers")
    assert response.status_code == 200
    assert {r["id"]: r["replaced_by"] for r in response.json()} == expected


def test_add_provider(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "New Prov", "provider": "openai", "model": "gpt-4", "is_default": True, "role": "standard"},
        )
        assert response.status_code == 201
        assert response.json()["name"] == "New Prov"


def test_update_provider(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put(
            "/providers/provider-1",
            json={
                "name": "Updated Name",
                "is_default": True,
                "api_key": "",  # should be ignored
            },
        )
        assert response.status_code == 200
        assert response.json()["name"] == "Updated Name"


def test_update_provider_not_found(mock_postgres):
    mock_postgres.provider_get.return_value = None
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put("/providers/provider-1", json={"name": "Updated Name"})
        assert response.status_code == 404


def test_delete_provider(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.delete("/providers/provider-1")
        assert response.status_code == 204


def test_duplicate_provider(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post("/providers/provider-1/duplicate", json={"name": "Duplicated"})
        assert response.status_code == 201
        assert response.json()["name"] == "Duplicated"


def test_duplicate_provider_not_found(mock_postgres):
    mock_postgres.provider_get.return_value = None
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post("/providers/provider-1/duplicate", json={"name": "Duplicated"})
        assert response.status_code == 404


def test_list_node_assignments(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.get("/assignments")
        assert response.status_code == 200
        assert len(response.json()) == 1


def test_upsert_node_assignment(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put(
            "/assignments/node-1",
            json={"provider_id": "provider-1", "param_overrides": {"temperature": 0.8}, "notes": "my note"},
        )
        assert response.status_code == 200
        assert response.json()["notes"] == "updated"


def test_upsert_node_assignment_not_found(mock_postgres):
    mock_postgres.node_assignment_get.return_value = None
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put("/assignments/node-1", json={"provider_id": "provider-1"})
        assert response.status_code == 404


def test_delete_node_assignment(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.delete("/assignments/node-1")
        assert response.status_code == 204


def test_discover_ollama_model_sync_empty_models():
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_response = MagicMock()
        mock_response.read.return_value = b'{"models": []}'
        mock_response.__enter__.return_value = mock_response
        mock_urlopen.return_value = mock_response

        assert _discover_ollama_model_sync("http://localhost:11434") == "qwen2.5:latest"


def test_add_provider_clear_existing_default(mock_postgres):
    mock_postgres.providers_list.return_value = [
        {"id": "prov1", "is_default": True},
        {"id": "prov2", "is_default": False},
    ]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "New Prov", "provider": "openai", "model": "gpt-4", "is_default": True, "role": "standard"},
        )
        assert response.status_code == 201


def test_update_provider_with_api_key(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put(
            "/providers/provider-1", json={"name": "Updated Name", "api_key": "new-api-key", "is_default": False}
        )
        assert response.status_code == 200


# Provider test endpoints


def _mock_provider_get(provider_type, base_url=None):
    return {
        "id": "test-id",
        "name": "Test",
        "provider": provider_type,
        "model": "test-model",
        "api_key": "test-key",
        "base_url": base_url,
    }


def test_test_provider_not_found(mock_postgres):
    mock_postgres.provider_get.return_value = None
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post("/providers/provider-1/test")
        assert response.status_code == 404


def test_test_provider_anthropic(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("anthropic")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.json.return_value = {"content": [{"text": "hello"}]}
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True
            assert response.json()["model_response"] == "hello"


def test_test_provider_openai(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("openai")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_github_models(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("github_models")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_google_ai_studio(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("google_ai_studio")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_error_response_never_contains_the_key(mock_postgres):
    """UX-4: upstream failures echo a redacted message — no key in the body."""
    mock_postgres.provider_get.return_value = _mock_provider_get("google_ai_studio")  # api_key "test-key"
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.side_effect = RuntimeError("upstream refused https://example.test/v1?key=test-key")
            response = client.post("/providers/test-id/test")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert "test-key" not in body["error"]
    assert "••••" in body["error"]


def test_test_provider_google_ai_studio_models_prefix(mock_postgres):
    p = _mock_provider_get("google_ai_studio")
    p["model"] = "models/test-model"
    mock_postgres.provider_get.return_value = p
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_ollama(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("ollama")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.json.return_value = {"models": [{"name": "llama3"}]}
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_groq(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("groq")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_openrouter(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("openrouter")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_z_ai(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("z_ai")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_minimax(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("minimax")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"content": [{"text": "ok"}]}
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_minimax_m2(mock_postgres):
    p = _mock_provider_get("minimax")
    p["model"] = "MiniMax-M2.7"
    mock_postgres.provider_get.return_value = p
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {"content": [{"text": "ok"}]}
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_custom(mock_postgres):
    p = _mock_provider_get("custom")
    p["base_url"] = "http://custom-url/v1"
    mock_postgres.provider_get.return_value = p
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is True


def test_test_provider_unknown(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("unknown_provider")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post("/providers/test-id/test")
        assert response.status_code == 200
        assert response.json()["ok"] is False


def test_test_provider_exception(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("openai")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
            mock_post.side_effect = Exception("HTTP Error")
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200
            assert response.json()["ok"] is False
            assert "HTTP Error" in response.json()["error"]


def test_test_provider_custom_no_base_url(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("custom")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post("/providers/test-id/test")
        assert response.status_code == 200
        assert response.json()["ok"] is False


def test_list_models_anthropic(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("anthropic")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "claude-3"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/anthropic")
            assert response.status_code == 200
            assert "claude-3" in response.json()


def test_list_models_openai(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("openai")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "gpt-4"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/openai")
            assert response.status_code == 200
            assert "gpt-4" in response.json()


def test_list_models_github_models(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("github_models")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = [{"id": "gpt-4"}]
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/github_models")
            assert response.status_code == 200
            assert "gpt-4" in response.json()


def test_list_models_custom(mock_postgres):
    p = _mock_provider_get("custom")
    p["base_url"] = "http://custom/v1"
    mock_postgres.providers_list.return_value = [p]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "custom-model"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/custom")
            assert response.status_code == 200
            assert "custom-model" in response.json()


def test_list_models_ollama_fallback(mock_postgres):
    mock_postgres.providers_list.return_value = []
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.get("/models/ollama")
        assert response.status_code == 200


def test_add_provider_is_default_existing(mock_postgres):
    mock_postgres.providers_list.return_value = [{"id": "1", "is_default": True}]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "x", "provider": "openai", "model": "gpt-4", "is_default": True, "role": "standard"},
        )
        assert response.status_code == 201


def test_test_provider_ollama_model_mismatch(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("ollama")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.json.return_value = {"models": [{"name": "wrong_model"}, {"name": "other"}]}
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200


def test_list_models_minimax(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("minimax")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "abab"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/minimax")
            assert response.status_code == 200
            assert "abab" in response.json()


def test_list_models_groq(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("groq")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "llama"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/groq")
            assert response.status_code == 200
            assert "llama" in response.json()


def test_list_models_openrouter(mock_postgres):
    mock_postgres.providers_list.return_value = [_mock_provider_get("openrouter")]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"data": [{"id": "anthropic/claude"}]}
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/openrouter")
            assert response.status_code == 200
            assert "anthropic/claude" in response.json()


def test_add_provider_not_default(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "New Prov", "provider": "openai", "model": "gpt-4", "is_default": False, "role": "standard"},
        )
        assert response.status_code == 201


def test_list_models_status_500_all(mock_postgres):
    providers = ["github_models", "google_ai_studio", "minimax", "groq", "openrouter", "openai"]
    for prov in providers:
        mock_postgres.providers_list.return_value = [_mock_provider_get(prov)]
        with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
            mock_response = MagicMock()
            mock_response.status_code = 500
            with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
                mock_get.return_value = mock_response
                response = client.get(f"/models/{prov}")
                assert response.status_code == 200


def test_list_models_custom_status_500(mock_postgres):
    p = _mock_provider_get("custom")
    p["base_url"] = "http://test"
    mock_postgres.providers_list.return_value = [p]
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.status_code = 500
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.get("/models/custom")
            assert response.status_code == 200


def test_test_provider_ollama_model_missing_no_installed(mock_postgres):
    mock_postgres.provider_get.return_value = _mock_provider_get("ollama")
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        mock_response = MagicMock()
        mock_response.json.return_value = {"models": []}
        mock_response.raise_for_status.return_value = None
        with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
            mock_get.return_value = mock_response
            response = client.post("/providers/test-id/test")
            assert response.status_code == 200


# One default provider per tier (SYS-4)


def test_add_default_provider_clears_only_its_own_tier(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "Heavy", "provider": "custom", "model": "m", "is_default": True, "role": "heavy"},
        )
    assert response.status_code == 201
    mock_postgres.unset_role_default.assert_awaited_once_with("heavy")
    # Only the new row is written: rows of other tiers are never touched.
    assert mock_postgres.provider_upsert.await_count == 1
    assert mock_postgres.provider_upsert.await_args.args[0]["role"] == "heavy"


def test_add_non_default_provider_clears_nothing(mock_postgres):
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.post(
            "/providers",
            json={"name": "Spare", "provider": "custom", "model": "m", "is_default": False, "role": "heavy"},
        )
    assert response.status_code == 201
    mock_postgres.unset_role_default.assert_not_awaited()


def test_update_to_default_clears_only_its_own_tier(mock_postgres):
    mock_postgres.provider_get.return_value = {**_mock_provider_get("openai"), "role": "light", "is_default": False}
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        response = client.put("/providers/provider-1", json={"is_default": True})
    assert response.status_code == 200
    mock_postgres.unset_role_default.assert_awaited_once_with("light", except_id="provider-1")
    mock_postgres.provider_set_default.assert_not_called()
    assert mock_postgres.provider_upsert.await_args.args[0]["is_default"] is True


# ---------------------------------------------------------------------------
# Embedding registered per chat model (SYS-4)
# ---------------------------------------------------------------------------


@pytest.fixture
def provider_rows(mock_postgres):
    """A chat row and an embedding row, read and written like the real table."""
    base = {"provider": "google_ai_studio", "api_key": "", "base_url": None, "status": "connected", "is_default": True}
    rows = {
        "chat": {**base, "id": "chat", "name": "Gemini", "model": "gemini-2.5-flash", "role": "standard"},
        "emb": {
            **base,
            "id": "emb",
            "name": "Vectors",
            "model": "gemini-embedding-001",
            "role": "embedding",
            "embedding_dimension": 3072,
        },
    }
    mock_postgres.provider_get.side_effect = lambda pid: rows.get(pid)
    mock_postgres.providers_list.side_effect = lambda: list(rows.values())
    mock_postgres.provider_upsert.side_effect = lambda row: rows.__setitem__(row["id"], row)
    with patch("monitor_ui.routers.llm_mgmt.get_postgres_client", return_value=mock_postgres):
        yield rows


def _measuring(result):
    side = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
    return patch("monitor_data.retrieval.embedder.measure_embedding_dimension", new=AsyncMock(**side))


def test_register_and_clear_the_embedding_of_a_chat_model(provider_rows):
    with patch("monitor_data.retrieval.reset_retrieval_service") as reset:
        response = client.put("/providers/chat", json={"embedding_provider_id": "emb"})
    assert response.json()["embedding_provider_id"] == "emb"
    assert provider_rows["chat"]["embedding_provider_id"] == "emb"
    # Without this the running process keeps using the previous model's index.
    reset.assert_called_once()

    response = client.put("/providers/chat", json={"embedding_provider_id": ""})
    assert response.json()["embedding_provider_id"] is None


@pytest.mark.parametrize("target", ["chat", "missing"])
def test_only_an_embedding_provider_can_be_registered(provider_rows, target):
    assert client.put("/providers/chat", json={"embedding_provider_id": target}).status_code == 422
    body = {"name": "n", "provider": "openai", "model": "m", "embedding_provider_id": target}
    assert client.post("/providers", json=body).status_code == 422


def test_an_embedding_in_use_cannot_be_removed_or_change_role(provider_rows):
    provider_rows["chat"]["embedding_provider_id"] = "emb"
    response = client.delete("/providers/emb")
    assert response.status_code == 409
    assert "Gemini" in response.json()["detail"]
    assert client.put("/providers/emb", json={"role": "light"}).status_code == 409


def test_a_new_embedding_provider_is_measured(provider_rows):
    body = {"name": "n", "provider": "openai", "model": "text-embedding-3-small", "role": "embedding"}
    with _measuring(1536):
        assert client.post("/providers", json=body).json()["embedding_dimension"] == 1536


def test_changing_the_embedding_model_measures_it_again(provider_rows):
    from monitor_data.retrieval.errors import EmbedderProviderError

    with _measuring(768):
        assert client.put("/providers/emb", json={"model": "small"}).json()["embedding_dimension"] == 768
    # An unreachable model must not keep the previous model's size.
    with _measuring(EmbedderProviderError("down")):
        assert client.put("/providers/emb", json={"model": "other"}).json()["embedding_dimension"] is None


def test_the_test_button_asks_an_embedding_model_for_a_vector(provider_rows):
    with _measuring(3072):
        result = client.post("/providers/emb/test").json()
    assert result["ok"] is True
    assert result["model_response"] == "3072-dimensional vector"


def test_the_test_button_uses_the_key_from_the_environment(provider_rows, monkeypatch):
    """It sent no key, so a provider the game could use never became connected,
    and the game silently went to another provider."""
    monkeypatch.setenv("GOOGLE_API_KEY", "from-env")
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=MagicMock())) as post:
        assert client.post("/providers/chat/test").json()["ok"] is True
    assert post.await_args.kwargs["headers"]["x-goog-api-key"] == "from-env"
    assert provider_rows["chat"]["status"] == "connected"
    assert provider_rows["chat"]["api_key"] == ""
