"""Configuration settings and secret hardening for realtime-gateway."""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.config import (
    ALLOWED_APP_ENVS,
    ALLOWED_JWT_ALGORITHMS,
    ALLOWED_LOG_LEVELS,
    MIN_PRODUCTION_SECRET_LENGTH,
    is_placeholder_secret,
    mask_url_credentials,
)
from shared.cors import DEFAULT_CORS_ORIGINS, parse_cors_origins

_APP_ENV_ALIASES: dict[str, str] = {
    "dev": "development",
    "prod": "production",
}


class RealtimeGatewaySettings(BaseSettings):
    """Environment-backed configuration for realtime-gateway (Port 8005)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
    debug: bool = False
    uvicorn_reload: bool = False
    readiness_probe_timeout_seconds: float = Field(default=3.0, gt=0.0, le=30.0)
    cors_origins: str = DEFAULT_CORS_ORIGINS
    cors_origin_regex: str | None = None

    redis_url: str = "redis://redis:6379/0"
    jwt_secret_key: str = "change_me_generate_32_byte_hex_secret"
    jwt_algorithm: str = "HS256"

    realtime_gateway_port: int = 8005
    ws_idle_timeout_seconds: float = 60.0
    ws_pubsub_poll_timeout_seconds: float = 0.02
    ws_send_timeout_seconds: float = 5.0
    ws_pubsub_reconnect_delay_seconds: float = 0.5
    ws_max_message_bytes: int = Field(default=8192, ge=256)
    ws_revalidation_interval_seconds: float = Field(default=5.0, ge=0.1)
    ws_shutdown_drain_seconds: float = Field(default=10.0, ge=0.0, le=60.0)
    ws_close_timeout_seconds: float = Field(default=2.0, gt=0.0, le=30.0)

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

    @field_validator("jwt_secret_key")
    @classmethod
    def _validate_non_blank_secret(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("JWT_SECRET_KEY must not be blank or whitespace-only.")
        return value

    @field_validator("redis_url")
    @classmethod
    def _validate_redis_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith(("redis://", "rediss://")):
            raise ValueError("REDIS_URL must use redis:// or rediss:// scheme.")
        return normalized

    @property
    def cors_origin_list(self) -> list[str]:
        """Return normalized unique CORS origins parsed from comma-separated string."""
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
    def validate_runtime_security(self) -> RealtimeGatewaySettings:
        """Enforce non-placeholder secrets and disabled debug flags in production/staging."""
        if not self.is_strict_env:
            return self

        errors: list[str] = []
        if self.debug:
            errors.append("DEBUG must be disabled (false) in production/staging.")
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
            "uvicorn_reload": self.uvicorn_reload,
            "readiness_probe_timeout_seconds": self.readiness_probe_timeout_seconds,
            "cors_origins": self.cors_origin_list,
            "redis_url": mask_url_credentials(self.redis_url),
            "jwt_secret_key": "***",
            "jwt_algorithm": self.jwt_algorithm,
            "realtime_gateway_port": self.realtime_gateway_port,
            "ws_idle_timeout_seconds": self.ws_idle_timeout_seconds,
            "ws_shutdown_drain_seconds": self.ws_shutdown_drain_seconds,
        }

    def __repr__(self) -> str:
        summary = ", ".join(f"{key}={value!r}" for key, value in self.redacted_summary().items())
        return f"{type(self).__name__}({summary})"
