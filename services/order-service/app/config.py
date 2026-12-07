"""Configuration settings for order-service."""

from pydantic_settings import BaseSettings, SettingsConfigDict


class OrderServiceSettings(BaseSettings):
    """Environment-backed configuration for order-service (Port 8003)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: str = "https://localhost,http://localhost:5173"

    database_url: str = (
        "postgresql+asyncpg://restaurant_app:change_me_local_dev_only@postgres:5432/restaurant_saas"
    )
    redis_url: str = "redis://redis:6379/0"

    jwt_secret_key: str = "change_me_generate_32_byte_hex_secret"
    jwt_algorithm: str = "HS256"
    qr_token_secret_key: str = "change_me_generate_32_byte_qr_secret"

    order_service_port: int = 8003
    default_currency: str = "TRY"

    @property
    def cors_origin_list(self) -> list[str]:
        """Return non-empty CORS origins parsed from comma-separated string."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]
