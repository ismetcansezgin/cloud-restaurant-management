"""Configuration settings for auth-service."""

from __future__ import annotations

from pydantic import Field

from shared.config import BaseServiceSettings


class AuthServiceSettings(BaseServiceSettings):
    """Environment-backed configuration for auth-service (Port 8001)."""

    auth_service_port: int = Field(default=8001, ge=1, le=65535)
    login_rate_limit_max_attempts: int = Field(default=10, ge=1)
    login_rate_limit_window_seconds: int = Field(default=300, ge=1)
