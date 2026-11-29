"""
MONITOR UI Backend — application config.

Reads from the same .env as the rest of the stack.
"""

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from monitor_data.config import dotenv_disabled


class UISettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=None if dotenv_disabled() else ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Server
    ui_host: str = Field(default="0.0.0.0", alias="UI_HOST")
    ui_port: int = Field(default=8000, alias="UI_PORT")
    ui_cors_origins: str = Field(default="http://localhost:3000", alias="UI_CORS_ORIGINS")

    # Neo4j
    neo4j_uri: str = Field(default="bolt://localhost:7687", alias="NEO4J_URI")
    neo4j_user: str = Field(default="neo4j", alias="NEO4J_USER")
    neo4j_password: str = Field(default="", alias="NEO4J_PASSWORD")

    # MongoDB
    mongodb_uri: str = Field(default="mongodb://localhost:27017", alias="MONGODB_URI")
    mongodb_database: str = Field(default="monitor", alias="MONGODB_DATABASE")

    # Qdrant — accepts both QDRANT_URI (stack standard) and QDRANT_URL (legacy)
    qdrant_url: str | None = Field(default="http://localhost:6333", alias="QDRANT_URI")
    qdrant_url_alt: str | None = Field(default=None, alias="QDRANT_URL")

    @property
    def qdrant_endpoint(self) -> str:
        """Return whichever Qdrant URL is set, preferring QDRANT_URI."""
        return self.qdrant_url or self.qdrant_url_alt or "http://localhost:6333"

    # MinIO
    minio_endpoint: str = Field(default="localhost:9000", alias="MINIO_ENDPOINT")
    minio_access_key: str = Field(default="minioadmin", alias="MINIO_ACCESS_KEY")
    minio_secret_key: str = Field(default="", alias="MINIO_SECRET_KEY")
    minio_secure: bool = Field(default=False, alias="MINIO_SECURE")

    # PostgreSQL
    postgres_host: str = Field(default="localhost", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")
    postgres_user: str = Field(default="monitor", alias="POSTGRES_USER")
    postgres_password: str = Field(default="", alias="POSTGRES_PASSWORD")
    postgres_db: str = Field(default="monitor", alias="POSTGRES_DB")

    # LLM
    anthropic_api_key: str | None = Field(default=None, alias="ANTHROPIC_API_KEY")
    openai_api_key: str | None = Field(default=None, alias="OPENAI_API_KEY")
    github_models_token: str | None = Field(default=None, alias="GITHUB_MODELS_TOKEN")
    github_token: str | None = Field(default=None, alias="GITHUB_TOKEN")
    github_models_base_url: str = Field(default="https://models.github.ai/inference", alias="GITHUB_MODELS_BASE_URL")
    llm_model: str = Field(default="claude-sonnet-4-20250514", alias="LLM_MODEL")

    # Authentication / multi-tenancy (see docs/architecture/MULTI_TENANCY_PLAN.md).
    # MONITOR_AUTH_DISABLED is an explicit LOCAL-DEVELOPMENT exception only —
    # never set it on a reachable production host.
    monitor_auth_disabled: bool = Field(default=False, alias="MONITOR_AUTH_DISABLED")
    auth_session_cookie: str = Field(default="monitor_session", alias="AUTH_SESSION_COOKIE")
    auth_csrf_cookie: str = Field(default="monitor_csrf", alias="AUTH_CSRF_COOKIE")
    auth_csrf_header: str = Field(default="X-CSRF-Token", alias="AUTH_CSRF_HEADER")
    auth_session_ttl_hours: int = Field(default=168, alias="AUTH_SESSION_TTL_HOURS")
    # None → Secure cookies everywhere except explicit auth-disabled local dev.
    auth_cookie_secure: bool | None = Field(default=None, alias="AUTH_COOKIE_SECURE")
    # Comma-separated client IPs allowed to set X-Forwarded-For (reverse proxies).
    auth_trusted_proxies: str = Field(default="", alias="AUTH_TRUSTED_PROXIES")
    auth_login_rate_limit: int = Field(default=5, alias="AUTH_LOGIN_RATE_LIMIT")
    auth_rate_window_seconds: int = Field(default=60, alias="AUTH_RATE_WINDOW_SECONDS")
    auth_signup_rate_limit: int = Field(default=20, alias="AUTH_SIGNUP_RATE_LIMIT")
    # Public /share/* routes: bearer-token reads, per client IP + token.
    share_rate_limit: int = Field(default=120, alias="SHARE_RATE_LIMIT")
    api_token_max_ttl_days: int = Field(default=365, alias="API_TOKEN_MAX_TTL_DAYS")

    # Google OAuth (optional — unset client id disables the provider)
    google_client_id: str | None = Field(default=None, alias="GOOGLE_CLIENT_ID")
    google_client_secret: str | None = Field(default=None, alias="GOOGLE_CLIENT_SECRET")
    # Must be registered in the Google Cloud console; defaults to the Next.js
    # proxy path so cookies are set on the frontend origin.
    google_oauth_redirect_uri: str = Field(
        default="http://localhost:3000/api/auth/oauth/google/callback",
        alias="GOOGLE_OAUTH_REDIRECT_URI",
    )
    # Where the browser lands after a successful OAuth callback.
    auth_frontend_url: str = Field(default="http://localhost:3000", alias="AUTH_FRONTEND_URL")
    oauth_state_cookie: str = Field(default="monitor_oauth_state", alias="OAUTH_STATE_COOKIE")
    oauth_state_ttl_seconds: int = Field(default=600, alias="OAUTH_STATE_TTL_SECONDS")
    # Carry the signup invite through the Google OAuth round-trip (first login
    # follows the same MONITOR_SIGNUP_MODE rule as password signup).
    oauth_invite_cookie: str = Field(default="monitor_oauth_invite", alias="OAUTH_INVITE_COOKIE")

    # Signup mode: invite (default) | open | closed (UX-2).
    monitor_signup_mode: str = Field(default="invite", alias="MONITOR_SIGNUP_MODE")

    # SMTP for the emailed password-reset path (UX-2). Unset host = no email;
    # /api/auth/config then reports email_reset=false and forgot-password
    # still answers 202 without sending anything.
    monitor_smtp_host: str | None = Field(default=None, alias="MONITOR_SMTP_HOST")
    monitor_smtp_port: int = Field(default=587, alias="MONITOR_SMTP_PORT")
    monitor_smtp_user: str | None = Field(default=None, alias="MONITOR_SMTP_USER")
    monitor_smtp_password: str | None = Field(default=None, alias="MONITOR_SMTP_PASSWORD")
    monitor_smtp_from: str | None = Field(default=None, alias="MONITOR_SMTP_FROM")
    monitor_smtp_starttls: bool = Field(default=True, alias="MONITOR_SMTP_STARTTLS")
    # Absolute origin used to build reset/invite links in emails.
    monitor_public_url: str = Field(default="http://localhost:3000", alias="MONITOR_PUBLIC_URL")

    @field_validator("monitor_signup_mode", mode="before")
    @classmethod
    def _normalize_signup_mode(cls, value: object) -> object:
        """Accept the three documented modes case-insensitively; blank = invite."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return "invite"
        mode = str(value).strip().casefold()
        if mode not in {"invite", "open", "closed"}:
            raise ValueError("MONITOR_SIGNUP_MODE must be invite, open or closed")
        return mode

    @field_validator("monitor_smtp_port", mode="before")
    @classmethod
    def _blank_smtp_port_is_default(cls, value: object) -> object:
        """Read an empty MONITOR_SMTP_PORT as "not set" (same as AUTH_COOKIE_SECURE)."""
        if isinstance(value, str) and not value.strip():
            return 587
        return value

    @field_validator("monitor_smtp_starttls", mode="before")
    @classmethod
    def _blank_smtp_starttls_is_default(cls, value: object) -> object:
        """Read an empty MONITOR_SMTP_STARTTLS as "not set" (default on)."""
        if isinstance(value, str) and not value.strip():
            return True
        return value

    @field_validator("auth_cookie_secure", mode="before")
    @classmethod
    def _blank_cookie_secure_is_automatic(cls, value: object) -> object:
        """Read an empty AUTH_COOKIE_SECURE as "not set".

        ``env.example`` ships ``AUTH_COOKIE_SECURE=`` and documents empty as
        automatic. Pydantic cannot parse an empty string as a boolean, so
        without this a copied ``env.example`` stops the backend at import.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.ui_cors_origins.split(",")]

    @property
    def trusted_proxies_list(self) -> list[str]:
        return [p.strip() for p in self.auth_trusted_proxies.split(",") if p.strip()]

    @property
    def cookie_secure(self) -> bool:
        """Whether auth cookies carry the Secure attribute."""
        if self.auth_cookie_secure is not None:
            return self.auth_cookie_secure
        return not self.monitor_auth_disabled

    @property
    def google_oauth_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def smtp_configured(self) -> bool:
        """True when the emailed password-reset path can actually send."""
        return bool(self.monitor_smtp_host)

    @property
    def public_base_url(self) -> str:
        """Absolute origin for links built into emails (blank falls back)."""
        return (self.monitor_public_url or "http://localhost:3000").rstrip("/")


@lru_cache
def get_settings() -> UISettings:
    return UISettings()
