"""Shared environment configuration for backend microservices."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from .cors import DEFAULT_CORS_ORIGINS, parse_cors_origins


class BaseServiceSettings(BaseSettings):
    """Base configuration shared across backend FastAPI microservices and Alembic."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: str = DEFAULT_CORS_ORIGINS
    cors_origin_regex: str | None = None

    database_url: str = (
        "postgresql+asyncpg://restaurant_app:change_me_local_dev_only"
        "@postgres:5432/restaurant_saas"
    )
    database_admin_url: str = (
        "postgresql+asyncpg://postgres:change_me_admin_local_only"
        "@postgres:5432/restaurant_saas"
    )

    redis_url: str = "redis://redis:6379/0"

    jwt_secret_key: str = "change_me_generate_32_byte_hex_secret"
    jwt_algorithm: str = "HS256"
    jwt_access_token_expire_minutes: int = Field(default=60, ge=1)
    jwt_refresh_token_expire_days: int = Field(default=7, ge=1)

    qr_token_secret_key: str = "change_me_generate_32_byte_qr_secret"
    qr_token_expire_days: int = Field(default=365, ge=1)
    qr_max_token_length: int = Field(default=2048, ge=128)
    qr_order_rate_limit_max_requests: int = Field(default=10, ge=1)
    qr_order_rate_limit_window_seconds: int = Field(default=60, ge=1)
    qr_read_rate_limit_max_requests: int = Field(default=60, ge=1)
    qr_read_rate_limit_window_seconds: int = Field(default=60, ge=1)
    qr_invalid_token_rate_limit_max_requests: int = Field(default=20, ge=1)
    qr_invalid_token_rate_limit_window_seconds: int = Field(default=60, ge=1)

    default_tax_rate: Decimal = Decimal("0.10")
    default_currency: str = "TRY"

    @property
    def cors_origin_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a clean deduplicated list."""
        return parse_cors_origins(self.cors_origins)


@lru_cache
def get_settings() -> BaseServiceSettings:
    """Return cached service settings loaded from environment / .env."""
    return BaseServiceSettings()
