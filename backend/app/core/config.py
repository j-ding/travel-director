"""Settings come from the environment (.env via Docker Compose). Never hard-code secrets."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    app_env: str = "production"
    log_level: str = "INFO"
    timezone: str = "America/New_York"

    database_url: SecretStr = Field(..., description="postgresql+psycopg://user:pass@db:5432/travel_director")

    # Bearer token Claude's connector sends to /mcp. Admin token guards /admin (tailnet/LAN only).
    mcp_bearer_token: SecretStr = Field(..., min_length=32)
    admin_token: SecretStr = Field(..., min_length=32)

    sources_file: str = "/srv/config/sources.yaml"
    scheduler_enabled: bool = True
    poll_jobs_enabled: bool = True     # false = scheduler runs (heartbeat) but no source polling
    heartbeat_seconds: int = 60

    # Optional provider keys (Phase 3+). Empty means the provider is off.
    serpapi_api_key: SecretStr | None = None
    duffel_api_key: SecretStr | None = None
    seats_aero_api_key: SecretStr | None = None
    serpapi_monthly_budget: int = Field(default=250, ge=0)   # hard local cap; SerpApi free plan = 250/month

    # Travel Intelligence Inbox (dedicated mailbox, never the personal one)
    inbox_imap_host: str | None = None
    inbox_imap_port: int = 993
    inbox_imap_user: str | None = None
    inbox_imap_password: SecretStr | None = None

    # Reddit script app (application-only OAuth, read-only)
    reddit_client_id: str | None = None
    reddit_client_secret: SecretStr | None = None

    def secret_values(self) -> list[str]:
        """Every configured secret, so the log redactor can scrub them."""
        out: list[str] = []
        for name in ("database_url", "mcp_bearer_token", "admin_token",
                     "serpapi_api_key", "duffel_api_key", "seats_aero_api_key",
                     "inbox_imap_password", "reddit_client_secret"):
            v = getattr(self, name)
            if v is not None and v.get_secret_value():
                out.append(v.get_secret_value())
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()
