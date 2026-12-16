"""Configuration settings for realtime-gateway."""

from pydantic_settings import BaseSettings, SettingsConfigDict

from shared.cors import DEFAULT_CORS_ORIGINS, parse_cors_origins


class RealtimeGatewaySettings(BaseSettings):
    """Environment-backed configuration for realtime-gateway (Port 8005)."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    log_level: str = "INFO"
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

    @property
    def cors_origin_list(self) -> list[str]:
        """Return normalized unique CORS origins parsed from comma-separated string."""
        return parse_cors_origins(self.cors_origins)
