"""Day 22 unit tests for hardened /readyz probes, debug-flag stripping, and .env validation."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from tests.conftest import InMemoryRedis

from shared.config import (
    BaseServiceSettings,
    is_placeholder_secret,
    mask_url_credentials,
    parse_env_file,
    validate_env_file,
    validate_env_secrets,
)

ROOT_DIR = Path(__file__).resolve().parents[2]

STRONG_JWT_SECRET = "prod-jwt-9f8e7d6c5b4a3210-alpha-beta-gamma"
STRONG_QR_SECRET = "prod-qr-1a2b3c4d5e6f7890-delta-epsilon-zeta"
STRONG_DB_PASSWORD = "ProdAppPassword_2026_Safe"
STRONG_DB_URL = f"postgresql+asyncpg://restaurant_app:{STRONG_DB_PASSWORD}@postgres:5432/restaurant"

SERVICE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("auth-service", "AuthServiceSettings", "/api/v1/auth"),
    ("menu-stock-service", "MenuStockServiceSettings", "/api/v1/menu"),
)


def _load_service(service_dir: str, settings_attr: str) -> tuple[ModuleType, ModuleType, type[Any]]:
    service_path = str(ROOT_DIR / "services" / service_dir)
    for name in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(name, None)
    sys.path.insert(0, service_path)
    try:
        config_mod = importlib.import_module("app.config")
        main_mod = importlib.import_module("app.main")
        return config_mod, main_mod, getattr(config_mod, settings_attr)
    finally:
        if sys.path and sys.path[0] == str(service_path):
            sys.path.pop(0)


def _strong_prod_env() -> dict[str, str]:
    return {
        "APP_ENV": "production",
        "LOG_LEVEL": "INFO",
        "DEBUG": "false",
        "SQL_ECHO": "false",
        "UVICORN_RELOAD": "false",
        "CORS_ORIGINS": "https://app.restaurant.example.com",
        "DATABASE_URL": STRONG_DB_URL,
        "REDIS_URL": "redis://redis:6379/0",
        "JWT_SECRET_KEY": STRONG_JWT_SECRET,
        "QR_TOKEN_SECRET_KEY": STRONG_QR_SECRET,
    }


class _ScalarOneResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar(self) -> Any:
        return self._value


class _ProbeSession:
    def __init__(self, *, healthy: bool) -> None:
        self._healthy = healthy

    async def execute(self, statement: Any) -> _ScalarOneResult:
        del statement
        if not self._healthy:
            raise ConnectionError("PostgreSQL unreachable")
        return _ScalarOneResult(1)

    async def __aenter__(self) -> _ProbeSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb


class _ProbeSessionFactory:
    def __init__(self, *, healthy: bool) -> None:
        self._healthy = healthy

    def __call__(self) -> _ProbeSession:
        return _ProbeSession(healthy=self._healthy)


class _SlowRedis:
    def __init__(self, delay_seconds: float) -> None:
        self._delay_seconds = delay_seconds

    async def ping(self) -> bool:
        await asyncio.sleep(self._delay_seconds)
        return True

    async def aclose(self) -> None:
        return None


@pytest.mark.parametrize(("service_dir", "settings_attr", "prefix"), SERVICE_SPECS)
def test_prefixed_and_root_probes_cover_healthy_degraded_and_shutdown(
    service_dir: str,
    settings_attr: str,
    prefix: str,
) -> None:
    _, main_mod, settings_cls = _load_service(service_dir, settings_attr)
    settings = settings_cls(
        _env_file=None,
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
    )

    async def db_ok() -> bool:
        return True

    async def db_down() -> bool:
        return False

    async def db_boom() -> bool:
        raise RuntimeError("DB socket reset")

    app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(healthy=True),
        db_checker=db_ok,
    )
    with TestClient(app) as client:
        for path in (f"{prefix}/healthz", "/healthz"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json() == {"status": "ok", "service": service_dir}

        for path in (f"{prefix}/readyz", "/readyz"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json() == {
                "status": "ok",
                "service": service_dir,
                "checks": {"postgres": True, "redis": True},
            }

        # Shutdown mode fails /readyz while keeping /healthz alive.
        app.state.is_shutting_down = True
        assert client.get("/healthz").status_code == 200
        shut_resp = client.get(f"{prefix}/readyz")
        assert shut_resp.status_code == 503
        assert shut_resp.headers.get("cache-control") == "no-store"
        assert shut_resp.json() == {
            "status": "shutting_down",
            "service": service_dir,
            "checks": {"postgres": False, "redis": False},
        }

    # Degraded DB and raising DB checker return 503 (never 500).
    for bad_checker in (db_down, db_boom):
        degraded_db = main_mod.create_app(
            settings,
            redis_client=InMemoryRedis(healthy=True),
            db_checker=bad_checker,
        )
        with TestClient(degraded_db) as client:
            resp = client.get(f"{prefix}/readyz")
            assert resp.status_code == 503
            assert resp.headers.get("cache-control") == "no-store"
            assert resp.json()["checks"] == {"postgres": False, "redis": True}

    # Degraded Redis returns 503.
    degraded_redis = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(healthy=False),
        db_checker=db_ok,
    )
    with TestClient(degraded_redis) as client:
        resp = client.get("/readyz")
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json()["checks"] == {"postgres": True, "redis": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(("service_dir", "settings_attr", "prefix"), SERVICE_SPECS)
async def test_readyz_enforces_timeout_and_session_factory_fallback(
    service_dir: str,
    settings_attr: str,
    prefix: str,
) -> None:
    _, main_mod, settings_cls = _load_service(service_dir, settings_attr)
    settings = settings_cls(
        _env_file=None,
        readiness_probe_timeout_seconds=0.05,
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
    )

    async def slow_db() -> bool:
        await asyncio.sleep(0.5)
        return True

    timeout_app = main_mod.create_app(
        settings,
        redis_client=_SlowRedis(delay_seconds=0.5),
        db_checker=slow_db,
    )
    async with AsyncClient(transport=ASGITransport(app=timeout_app), base_url="http://test") as c:
        start = time.monotonic()
        resp = await c.get(f"{prefix}/readyz")
        elapsed = time.monotonic() - start
        assert resp.status_code == 503
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json()["checks"] == {"postgres": False, "redis": False}
        assert elapsed < 0.35

    ok_factory_app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(healthy=True),
        db_session_factory=_ProbeSessionFactory(healthy=True),
    )
    async with AsyncClient(
        transport=ASGITransport(app=ok_factory_app),
        base_url="http://test",
    ) as c:
        resp = await c.get(f"{prefix}/readyz")
        assert resp.status_code == 200
        assert resp.json()["checks"] == {"postgres": True, "redis": True}

    bad_factory_app = main_mod.create_app(
        settings,
        redis_client=InMemoryRedis(healthy=True),
        db_session_factory=_ProbeSessionFactory(healthy=False),
    )
    async with AsyncClient(
        transport=ASGITransport(app=bad_factory_app),
        base_url="http://test",
    ) as c:
        resp = await c.get(f"{prefix}/readyz")
        assert resp.status_code == 503
        assert resp.json()["checks"] == {"postgres": False, "redis": True}


@pytest.mark.parametrize(("service_dir", "settings_attr", "prefix"), SERVICE_SPECS)
def test_debug_flags_docs_and_exception_handler_hardening(
    service_dir: str,
    settings_attr: str,
    prefix: str,
) -> None:
    del prefix
    _, main_mod, settings_cls = _load_service(service_dir, settings_attr)

    dev_settings = settings_cls(_env_file=None, app_env="development")
    dev_app = main_mod.create_app(dev_settings, redis_client=InMemoryRedis(healthy=True))
    assert dev_app.debug is False
    with TestClient(dev_app) as client:
        assert client.get("/openapi.json").status_code == 200

    prod_settings = settings_cls(
        _env_file=None,
        app_env="production",
        log_level="INFO",
        debug=False,
        sql_echo=False,
        uvicorn_reload=False,
        cors_origins="https://app.restaurant.example.com",
        database_url=STRONG_DB_URL,
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
    )
    prod_app = main_mod.create_app(prod_settings, redis_client=InMemoryRedis(healthy=True))
    assert prod_app.debug is False

    @prod_app.get("/_boom_test")
    async def _boom() -> dict[str, str]:
        raise RuntimeError(f"leaked secret {STRONG_JWT_SECRET}")

    with TestClient(prod_app, raise_server_exceptions=False) as client:
        assert client.get("/docs").status_code == 404
        assert client.get("/redoc").status_code == 404
        assert client.get("/openapi.json").status_code == 404

        boom_resp = client.get("/_boom_test")
        assert boom_resp.status_code == 500
        assert boom_resp.headers.get("cache-control") == "no-store"
        assert boom_resp.json() == {"detail": "Internal server error."}
        assert STRONG_JWT_SECRET not in boom_resp.text
        assert "Traceback" not in boom_resp.text


def test_env_example_and_gitignore_secret_hygiene() -> None:
    env_example = ROOT_DIR / ".env.example"
    parsed = parse_env_file(env_example)
    assert "JWT_SECRET_KEY" in parsed
    assert "QR_TOKEN_SECRET_KEY" in parsed
    assert "DATABASE_URL" in parsed

    # Development defaults in .env.example remain valid.
    assert validate_env_file(env_example, target_env="development") == []

    # Production validation rejects placeholder values without echoing raw secret strings.
    prod_errors = validate_env_file(env_example, target_env="production")
    assert prod_errors
    joined = " | ".join(prod_errors)
    assert "JWT_SECRET_KEY" in joined
    assert "QR_TOKEN_SECRET_KEY" in joined
    assert "DATABASE_URL" in joined
    assert parsed["JWT_SECRET_KEY"] not in joined
    assert parsed["QR_TOKEN_SECRET_KEY"] not in joined

    gitignore_lines = {
        line.strip()
        for line in (ROOT_DIR / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert {".env", ".env.local", ".env.*.local"}.issubset(gitignore_lines)


def test_production_env_validation_rejects_debug_and_weak_secrets() -> None:
    # Strong production configuration passes cleanly.
    base_env = _strong_prod_env()
    assert validate_env_secrets(base_env, target_env="production") == []
    assert validate_env_secrets(base_env, target_env="staging") == []

    invalid_cases: tuple[tuple[str, str, str], ...] = (
        ("DEBUG", "true", "DEBUG"),
        ("SQL_ECHO", "true", "SQL_ECHO"),
        ("UVICORN_RELOAD", "true", "UVICORN_RELOAD"),
        ("LOG_LEVEL", "DEBUG", "LOG_LEVEL"),
        ("JWT_SECRET_KEY", "change_me_" + "x" * 32, "JWT_SECRET_KEY"),
        ("JWT_SECRET_KEY", "short-secret-1234", "JWT_SECRET_KEY"),
        ("JWT_SECRET_KEY", "a" * 40, "JWT_SECRET_KEY"),
        ("QR_TOKEN_SECRET_KEY", STRONG_JWT_SECRET, "distinct"),
        (
            "DATABASE_URL",
            "postgresql+asyncpg://postgres:StrongPass_2026_Safe@postgres:5432/restaurant",
            "postgres",
        ),
        (
            "DATABASE_URL",
            "postgresql+asyncpg://restaurant_app:weak@postgres:5432/restaurant",
            "DATABASE_URL",
        ),
        ("CORS_ORIGINS", "*", "CORS_ORIGINS"),
        ("JWT_ALGORITHM", "none", "JWT_ALGORITHM"),
    )

    for key, bad_value, expected_token in invalid_cases:
        candidate = dict(base_env)
        candidate[key] = bad_value
        errors = validate_env_secrets(candidate, target_env="production")
        assert errors, f"Expected validation error for {key}={bad_value!r}"
        joined = " ".join(errors)
        assert expected_token in joined, f"Expected {expected_token!r} in {errors!r}"
        if key in {"JWT_SECRET_KEY", "QR_TOKEN_SECRET_KEY"}:
            assert bad_value not in joined

    assert is_placeholder_secret("change_me_value") is True
    assert is_placeholder_secret("zzzzzzzzzzzzzzzz") is True
    assert is_placeholder_secret(STRONG_JWT_SECRET) is False
    assert mask_url_credentials(STRONG_DB_URL) == (
        "postgresql+asyncpg://restaurant_app:***@postgres:5432/restaurant"
    )
    assert STRONG_DB_PASSWORD not in mask_url_credentials(STRONG_DB_URL)

    prod_settings = BaseServiceSettings(
        _env_file=None,
        app_env="production",
        log_level="INFO",
        cors_origins="https://app.restaurant.example.com",
        database_url=STRONG_DB_URL,
        database_admin_url=(
            "postgresql+asyncpg://postgres:AdminPass_2026_Safe@postgres:5432/restaurant"
        ),
        redis_url="redis://default:RedisPass_2026_Safe@redis:6379/0",
        jwt_secret_key=STRONG_JWT_SECRET,
        qr_token_secret_key=STRONG_QR_SECRET,
    )
    summary = prod_settings.redacted_summary()
    rendered = repr(prod_settings)
    assert summary["jwt_secret_key"] == "***"
    assert summary["qr_token_secret_key"] == "***"
    for leaked in (STRONG_JWT_SECRET, STRONG_QR_SECRET, STRONG_DB_PASSWORD, "AdminPass_2026_Safe"):
        assert leaked not in rendered
        assert leaked not in str(summary)

    with pytest.raises(ValidationError):
        BaseServiceSettings(
            _env_file=None,
            app_env="production",
            jwt_secret_key="tiny",
            qr_token_secret_key=STRONG_QR_SECRET,
            database_url=STRONG_DB_URL,
        )
