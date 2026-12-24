"""Shared environment configuration and secret hardening for backend microservices."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .cors import DEFAULT_CORS_ORIGINS, parse_cors_origins

ALLOWED_APP_ENVS: frozenset[str] = frozenset({"development", "test", "staging", "production"})
ALLOWED_LOG_LEVELS: frozenset[str] = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
ALLOWED_JWT_ALGORITHMS: frozenset[str] = frozenset({"HS256", "HS384", "HS512"})
MIN_PRODUCTION_SECRET_LENGTH = 32
MIN_PRODUCTION_DB_PASSWORD_LENGTH = 12

_APP_ENV_ALIASES: dict[str, str] = {
    "dev": "development",
    "prod": "production",
}

_PLACEHOLDER_SECRET_MARKERS: tuple[str, ...] = (
    "change_me",
    "local_dev_only",
    "admin_local_only",
    "placeholder",
    "example",
    "replace_me",
    "your_secret",
    "changeme",
    "default_secret",
)


def is_placeholder_secret(value: str) -> bool:
    """Return True if a secret is blank, contains placeholder markers, or has low entropy."""
    normalized = value.strip()
    if not normalized:
        return True
    lowered = normalized.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_SECRET_MARKERS):
        return True
    return len(set(normalized)) < 4


def mask_url_credentials(url: str) -> str:
    """Mask any password component in a connection URL while preserving host/path metadata."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "***"
    if not parsed.password:
        return url

    username = parsed.username or ""
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    netloc = f"{username}:***@{host}{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE entries from a `.env` file, ignoring comments and blank lines."""
    entries: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            entries[key] = value
    return entries


class BaseServiceSettings(BaseSettings):
    """Base configuration shared across backend FastAPI microservices and Alembic."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    log_level: str = "INFO"
    debug: bool = False
    sql_echo: bool = False
    uvicorn_reload: bool = False
    readiness_probe_timeout_seconds: float = Field(default=3.0, gt=0.0, le=30.0)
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

    @field_validator("app_env")
    @classmethod
    def _validate_app_env(cls, value: str) -> str:
        normalized = value.strip().lower()
        normalized = _APP_ENV_ALIASES.get(normalized, normalized)
        if normalized not in ALLOWED_APP_ENVS:
            allowed = ", ".join(sorted(ALLOWED_APP_ENVS))
            raise ValueError(f"APP_ENV must be one of: {allowed}.")
        return normalized

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in ALLOWED_LOG_LEVELS:
            allowed = ", ".join(sorted(ALLOWED_LOG_LEVELS))
            raise ValueError(f"LOG_LEVEL must be one of: {allowed}.")
        return normalized

    @field_validator("jwt_algorithm")
    @classmethod
    def _validate_jwt_algorithm(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in ALLOWED_JWT_ALGORITHMS:
            allowed = ", ".join(sorted(ALLOWED_JWT_ALGORITHMS))
            raise ValueError(f"JWT_ALGORITHM must be one of: {allowed}.")
        return normalized

    @field_validator("jwt_secret_key", "qr_token_secret_key")
    @classmethod
    def _validate_non_blank_secret(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Secret keys must not be blank or whitespace-only.")
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith(("postgresql+asyncpg://", "postgresql://")):
            raise ValueError("DATABASE_URL must use postgresql+asyncpg:// or postgresql:// scheme.")
        return normalized

    @field_validator("redis_url")
    @classmethod
    def _validate_redis_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL must use redis:// or rediss:// scheme.")
        return normalized

    @property
    def cors_origin_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a clean deduplicated list."""
        return parse_cors_origins(self.cors_origins)

    @property
    def is_production(self) -> bool:
        """Return True when running in production mode."""
        return self.app_env == "production"

    @property
    def is_strict_env(self) -> bool:
        """Return True when strict production/staging security checks are enforced."""
        return self.app_env in {"production", "staging"}

    @model_validator(mode="after")
    def validate_runtime_security(self) -> BaseServiceSettings:
        """Enforce non-placeholder secrets and disabled debug flags in production/staging."""
        if not self.is_strict_env:
            return self

        errors: list[str] = []

        if self.debug:
            errors.append("DEBUG must be disabled (false) in production/staging.")
        if self.sql_echo:
            errors.append("SQL_ECHO must be disabled (false) in production/staging.")
        if self.uvicorn_reload:
            errors.append("UVICORN_RELOAD must be disabled (false) in production/staging.")
        if self.log_level == "DEBUG":
            errors.append("LOG_LEVEL cannot be DEBUG in production/staging.")

        if (
            len(self.jwt_secret_key.strip()) < MIN_PRODUCTION_SECRET_LENGTH
            or is_placeholder_secret(self.jwt_secret_key)
        ):
            errors.append(
                "JWT_SECRET_KEY must be a non-placeholder secret of at least "
                f"{MIN_PRODUCTION_SECRET_LENGTH} characters in production/staging."
            )

        if (
            len(self.qr_token_secret_key.strip()) < MIN_PRODUCTION_SECRET_LENGTH
            or is_placeholder_secret(self.qr_token_secret_key)
        ):
            errors.append(
                "QR_TOKEN_SECRET_KEY must be a non-placeholder secret of at least "
                f"{MIN_PRODUCTION_SECRET_LENGTH} characters in production/staging."
            )

        if self.jwt_secret_key == self.qr_token_secret_key:
            errors.append(
                "JWT_SECRET_KEY and QR_TOKEN_SECRET_KEY must be distinct in production/staging."
            )

        parsed_db = urlsplit(self.database_url)
        if parsed_db.username == "postgres":
            errors.append(
                "DATABASE_URL must use a least-privilege non-superuser role "
                "(not 'postgres') in production/staging."
            )
        db_password = parsed_db.password or ""
        if len(db_password) < MIN_PRODUCTION_DB_PASSWORD_LENGTH or is_placeholder_secret(
            db_password
        ):
            errors.append(
                "DATABASE_URL must contain a non-placeholder password of at least "
                f"{MIN_PRODUCTION_DB_PASSWORD_LENGTH} characters in production/staging."
            )

        origins = self.cors_origin_list
        if not origins or "*" in origins:
            errors.append(
                "CORS_ORIGINS must specify explicit non-wildcard origins in production/staging."
            )

        if errors:
            raise ValueError("; ".join(errors))
        return self

    def redacted_summary(self) -> dict[str, Any]:
        """Return a log-safe configuration summary with secrets and URL credentials masked."""
        return {
            "app_env": self.app_env,
            "log_level": self.log_level,
            "debug": self.debug,
            "sql_echo": self.sql_echo,
            "uvicorn_reload": self.uvicorn_reload,
            "readiness_probe_timeout_seconds": self.readiness_probe_timeout_seconds,
            "cors_origins": self.cors_origin_list,
            "database_url": mask_url_credentials(self.database_url),
            "database_admin_url": mask_url_credentials(self.database_admin_url),
            "redis_url": mask_url_credentials(self.redis_url),
            "jwt_secret_key": "***",
            "jwt_algorithm": self.jwt_algorithm,
            "jwt_access_token_expire_minutes": self.jwt_access_token_expire_minutes,
            "jwt_refresh_token_expire_days": self.jwt_refresh_token_expire_days,
            "qr_token_secret_key": "***",
            "qr_token_expire_days": self.qr_token_expire_days,
            "default_currency": self.default_currency,
            "default_tax_rate": str(self.default_tax_rate),
        }

    def __repr__(self) -> str:
        summary = ", ".join(f"{key}={value!r}" for key, value in self.redacted_summary().items())
        return f"{type(self).__name__}({summary})"


def validate_env_secrets(
    env_values: Mapping[str, str],
    *,
    target_env: str = "production",
) -> list[str]:
    """Validate a `.env` key/value mapping against strict runtime rules without leaking secrets."""
    kwargs: dict[str, Any] = {
        key.strip().lower(): value for key, value in env_values.items() if key.strip()
    }
    kwargs["app_env"] = target_env

    try:
        BaseServiceSettings(_env_file=None, **kwargs)
    except ValidationError as exc:
        messages: list[str] = []
        for error in exc.errors(include_input=False, include_url=False):
            raw_msg = str(error.get("msg", "Invalid configuration."))
            clean_msg = raw_msg.removeprefix("Value error, ").strip()
            for part in clean_msg.split("; "):
                stripped = part.strip()
                if stripped:
                    messages.append(stripped)
        return messages
    return []


def validate_env_file(path: Path, *, target_env: str = "production") -> list[str]:
    """Validate a `.env` file on disk against `BaseServiceSettings` for `target_env`."""
    return validate_env_secrets(parse_env_file(path), target_env=target_env)


@lru_cache
def get_settings() -> BaseServiceSettings:
    """Return cached service settings loaded from environment / .env."""
    return BaseServiceSettings()
