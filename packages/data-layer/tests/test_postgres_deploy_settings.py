"""SYS-5: Postgres connection settings for hosted deploys (Fly Managed Postgres)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from monitor_data.config import Settings
from monitor_data.db import postgres as postgres_module
from monitor_data.db.postgres import PostgresClient

_PG_VARS = (
    "DATABASE_URL",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_STATEMENT_CACHE_SIZE",
)


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for name in _PG_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=None)


def test_dsn_built_from_fields_without_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(
        monkeypatch,
        POSTGRES_HOST="db.internal",
        POSTGRES_PORT="6543",
        POSTGRES_USER="u",
        POSTGRES_PASSWORD="p",
        POSTGRES_DB="d",
    )

    assert settings.postgres_dsn == "postgresql://u:p@db.internal:6543/d"


def test_database_url_wins_over_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "postgresql://fly-user:secret@pgbouncer.example.flympg.net:5432/fly-db?sslmode=require"
    settings = _settings(monkeypatch, DATABASE_URL=f"  {url} ", POSTGRES_HOST="ignored")

    assert settings.postgres_dsn == url


def test_blank_database_url_falls_back_to_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch, DATABASE_URL="   ", POSTGRES_HOST="h")

    assert "@h:" in settings.postgres_dsn


def test_statement_cache_size_defaults_to_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _settings(monkeypatch).postgres_statement_cache_size is None


def test_negative_statement_cache_size_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError):
        _settings(monkeypatch, POSTGRES_STATEMENT_CACHE_SIZE="-1")


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("0", 0), ("50", 50)])
def test_pool_receives_statement_cache_size(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: int | None
) -> None:
    env = {} if raw is None else {"POSTGRES_STATEMENT_CACHE_SIZE": raw}
    monkeypatch.setattr(postgres_module, "settings", _settings(monkeypatch, **env))
    captured: dict[str, Any] = {}

    async def fake_create_pool(dsn: str, **kwargs: Any) -> object:
        captured["dsn"] = dsn
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(postgres_module.asyncpg, "create_pool", fake_create_pool)
    client = PostgresClient(dsn="postgresql://x:y@h:1/d", min_size=1, max_size=3)

    asyncio.run(client._create_pool())

    assert captured["dsn"] == "postgresql://x:y@h:1/d"
    assert captured["min_size"] == 1
    assert captured["max_size"] == 3
    if expected is None:
        assert "statement_cache_size" not in captured
    else:
        assert captured["statement_cache_size"] == expected
