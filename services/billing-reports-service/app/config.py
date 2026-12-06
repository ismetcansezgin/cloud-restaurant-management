"""Configuration settings for billing-reports-service."""

from __future__ import annotations

from pydantic import Field

from shared.config import BaseServiceSettings


class BillingReportsServiceSettings(BaseServiceSettings):
    """Environment-backed configuration for billing-reports-service (Port 8004)."""

    billing_reports_service_port: int = Field(default=8004, ge=1, le=65535)
