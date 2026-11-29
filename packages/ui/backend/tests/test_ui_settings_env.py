"""SYS-6: UISettings reads the auth cookie flag the way env.example documents it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from monitor_ui.config import UISettings
from pydantic import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[4]


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> UISettings:
    for name in ("AUTH_COOKIE_SECURE", "MONITOR_AUTH_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return UISettings(_env_file=None)


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_cookie_secure_means_automatic(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    settings = _settings(monkeypatch, AUTH_COOKIE_SECURE=blank)

    assert settings.auth_cookie_secure is None
    assert settings.cookie_secure is True


def test_blank_cookie_secure_follows_auth_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(monkeypatch, AUTH_COOKIE_SECURE="", MONITOR_AUTH_DISABLED="true")

    assert settings.cookie_secure is False


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("false", False), ("1", True), ("0", False)])
def test_explicit_cookie_secure_is_kept(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    settings = _settings(monkeypatch, AUTH_COOKIE_SECURE=raw, MONITOR_AUTH_DISABLED="true")

    assert settings.auth_cookie_secure is expected
    assert settings.cookie_secure is expected


def test_nonsense_cookie_secure_is_still_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError):
        _settings(monkeypatch, AUTH_COOKIE_SECURE="maybe")


def test_env_example_loads_as_shipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A copied env.example must not stop the backend at import."""
    for name in ("AUTH_COOKIE_SECURE", "MONITOR_AUTH_DISABLED"):
        monkeypatch.delenv(name, raising=False)

    settings = UISettings(_env_file=REPO_ROOT / "env.example")

    assert settings.auth_cookie_secure is None


def test_tests_never_read_a_local_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """SYS-6: a developer's .env (e.g. MONITOR_AUTH_DISABLED=true) must not leak into tests.

    The repo-root conftest sets MONITOR_SKIP_DOTENV, so UISettings and the
    data-layer Settings are defined without an env_file.
    """
    from monitor_data.config import Settings, dotenv_disabled

    assert dotenv_disabled()
    assert os.environ.get("LITELLM_MODE") == "PRODUCTION"  # litellm's own load_dotenv()
    assert UISettings.model_config.get("env_file") is None
    assert Settings.model_config.get("env_file") is None

    (tmp_path / ".env").write_text("MONITOR_AUTH_DISABLED=true\nUI_PORT=9123\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MONITOR_AUTH_DISABLED", raising=False)
    monkeypatch.delenv("UI_PORT", raising=False)
    settings = UISettings()
    assert settings.monitor_auth_disabled is False
    assert settings.ui_port == 8000


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("true", True), ("YES", True), ("", False), ("0", False)],
)
def test_dotenv_disabled_flag(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    from monitor_data.config import dotenv_disabled

    monkeypatch.setenv("MONITOR_SKIP_DOTENV", value)
    assert dotenv_disabled() is expected
