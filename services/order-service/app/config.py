"""Configuration settings for order-service."""

from __future__ import annotations

from pydantic import Field

from shared.config import BaseServiceSettings


class OrderServiceSettings(BaseServiceSettings):
    """Environment-backed configuration for order-service (Port 8003)."""

    order_service_port: int = Field(default=8003, ge=1, le=65535)
    idempotency_ttl_hours: int = Field(default=24, ge=1)
    menu_cache_ttl_seconds: int = Field(default=300, ge=1)
    qr_order_rate_limit_max_requests: int = Field(default=10, ge=1)
    qr_order_rate_limit_window_seconds: int = Field(default=60, ge=1)
