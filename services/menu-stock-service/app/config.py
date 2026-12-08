"""Configuration settings for menu-stock-service."""

from __future__ import annotations

from pydantic import Field

from shared.config import BaseServiceSettings


class MenuStockServiceSettings(BaseServiceSettings):
    """Environment-backed configuration for menu-stock-service (Port 8002)."""

    menu_stock_service_port: int = Field(default=8002, ge=1, le=65535)
    menu_cache_ttl_seconds: int = Field(default=300, ge=1)
