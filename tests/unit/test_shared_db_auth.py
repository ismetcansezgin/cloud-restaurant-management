"""Unit tests for RLS DB session context binding, Argon2id, JWT, QR tokens, and RBAC."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Annotated
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from shared.auth import CurrentUser, get_current_user, require_cashier, require_manager
from shared.config import BaseServiceSettings
from shared.db import get_tenant_db_session, set_tenant_context
from shared.models import UserRole
from shared.security import (
    InvalidTokenError,
    TokenExpiredError,
    create_access_token,
    create_qr_token,
    create_refresh_token,
    decode_jwt_token,
    decode_qr_token,
    hash_password,
    verify_password,
)


class _SimulatedRLSSession:
    """In-memory async session simulating PostgreSQL `SET LOCAL app.tenant_id` filtering."""

    def __init__(self, rows: list[dict[str, str]]) -> None:
        self._rows = rows
        self._active_tenant_id: str | None = None
        self.executed: list[tuple[str, dict[str, object] | None]] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement: object, params: dict[str, object] | None = None) -> None:
        sql = str(statement)
        self.executed.append((sql, params))
        if "set_config('app.tenant_id'" in sql and params is not None:
            self._active_tenant_id = str(params["tenant_id"])

    def query_visible_rows(self) -> list[dict[str, str]]:
        if not self._active_tenant_id:
            return []
        return [row for row in self._rows if row["tenant_id"] == self._active_tenant_id]

    async def __aenter__(self) -> _SimulatedRLSSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None:
            self.rolled_back = True
        else:
            self.committed = True

    def begin(self) -> _SimulatedRLSSession:
        return self


class _FakeRedis:
    def __init__(self) -> None:
        self._keys: set[str] = set()

    def revoke(self, key: str) -> None:
        self._keys.add(key)

    async def exists(self, key: str) -> int:
        return 1 if key in self._keys else 0


@pytest.mark.asyncio
async def test_set_tenant_context_validates_uuid_and_sets_local_config() -> None:
    tenant_id = uuid4()
    session = _SimulatedRLSSession(rows=[])

    bound = await set_tenant_context(session, str(tenant_id))  # type: ignore[arg-type]
    assert bound == tenant_id
    assert len(session.executed) == 1
    sql, params = session.executed[0]
    assert "set_config('app.tenant_id', :tenant_id, true)" in sql
    assert params == {"tenant_id": str(tenant_id)}

    with pytest.raises(ValueError):
        await set_tenant_context(session, "not-a-valid-uuid")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_tenant_db_session_hides_other_tenant_rows() -> None:
    tenant_a = uuid4()
    tenant_b = uuid4()
    rows = [
        {"tenant_id": str(tenant_a), "item": "Adana Kebap"},
        {"tenant_id": str(tenant_b), "item": "Pizza Margherita"},
    ]
    sim_session = _SimulatedRLSSession(rows=rows)

    # Fail-closed before any tenant is bound.
    assert sim_session.query_visible_rows() == []

    fake_request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(db_session_factory=lambda: sim_session))
    )
    caller = CurrentUser(
        id=uuid4(),
        tenant_id=tenant_a,
        role=UserRole.WAITER,
        jti=str(uuid4()),
        exp=9999999999,
    )

    gen = get_tenant_db_session(fake_request, caller)  # type: ignore[arg-type]
    yielded = await anext(gen)
    visible = yielded.query_visible_rows()  # type: ignore[attr-defined]
    assert visible == [{"tenant_id": str(tenant_a), "item": "Adana Kebap"}]
    with pytest.raises(StopAsyncIteration):
        await anext(gen)
    assert sim_session.committed is True


def test_argon2id_hashing_and_verification() -> None:
    hashed = hash_password("SecretPass123!")
    assert hashed.startswith("$argon2id$")
    assert verify_password("SecretPass123!", hashed) is True
    assert verify_password("WrongPass!", hashed) is False
    assert verify_password("", hashed) is False


def test_jwt_and_qr_token_lifecycle() -> None:
    settings = BaseServiceSettings(
        jwt_secret_key="test-jwt-secret-key-32-bytes-minimum",
        qr_token_secret_key="test-qr-secret-key-32-bytes-minimum!",
    )
    user_id = uuid4()
    tenant_id = uuid4()
    table_id = uuid4()

    access = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )
    decoded_access = decode_jwt_token(access, expected_type="access", settings=settings)
    assert decoded_access.sub == user_id
    assert decoded_access.tenant_id == tenant_id
    assert decoded_access.role == UserRole.MANAGER
    assert decoded_access.type == "access"

    with pytest.raises(InvalidTokenError):
        decode_jwt_token(access, expected_type="refresh", settings=settings)

    refresh = create_refresh_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    decoded_refresh = decode_jwt_token(refresh, expected_type="refresh", settings=settings)
    assert decoded_refresh.type == "refresh"

    expired = create_access_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=UserRole.CHEF,
        settings=settings,
        expires_delta=timedelta(seconds=-5),
    )
    with pytest.raises(TokenExpiredError):
        decode_jwt_token(expired, expected_type="access", settings=settings)

    with pytest.raises(InvalidTokenError):
        decode_jwt_token(f"{access}tampered", expected_type="access", settings=settings)

    qr_token = create_qr_token(
        tenant_id=tenant_id,
        table_id=table_id,
        table_number=5,
        qr_version=2,
        settings=settings,
    )
    decoded_qr = decode_qr_token(qr_token, settings=settings)
    assert decoded_qr.typ == "table_qr"
    assert decoded_qr.tenant_id == tenant_id
    assert decoded_qr.table_id == table_id
    assert decoded_qr.table_number == 5
    assert decoded_qr.qr_version == 2


@pytest.mark.asyncio
async def test_fastapi_auth_and_rbac_dependencies() -> None:
    settings = BaseServiceSettings(jwt_secret_key="test-jwt-secret-key-32-bytes-minimum")
    fake_redis = _FakeRedis()

    app = FastAPI()
    app.state.settings = settings
    app.state.redis = fake_redis

    @app.get("/me")
    async def me(
        user: Annotated[CurrentUser, Depends(get_current_user)],
    ) -> dict[str, str]:
        return {
            "user_id": str(user.id),
            "tenant_id": str(user.tenant_id),
            "role": user.role.value,
        }

    @app.post("/manager-only")
    async def manager_only(
        user: Annotated[CurrentUser, Depends(require_manager)],
    ) -> dict[str, str]:
        return {"ok": str(user.id)}

    @app.post("/cashier-only")
    async def cashier_only(
        user: Annotated[CurrentUser, Depends(require_cashier)],
    ) -> dict[str, str]:
        return {"ok": str(user.id)}

    tenant_id = uuid4()
    waiter_id = uuid4()
    manager_id = uuid4()

    waiter_token = create_access_token(
        user_id=waiter_id,
        tenant_id=tenant_id,
        role=UserRole.WAITER,
        settings=settings,
    )
    manager_token = create_access_token(
        user_id=manager_id,
        tenant_id=tenant_id,
        role=UserRole.MANAGER,
        settings=settings,
    )

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Missing token -> 401
        resp = await client.get("/me")
        assert resp.status_code == 401

        # Valid waiter -> 200 on /me, 403 on manager-only & cashier-only
        resp = await client.get("/me", headers={"Authorization": f"Bearer {waiter_token}"})
        assert resp.status_code == 200
        assert UUID(resp.json()["tenant_id"]) == tenant_id

        resp = await client.post(
            "/manager-only",
            headers={"Authorization": f"Bearer {waiter_token}"},
        )
        assert resp.status_code == 403

        resp = await client.post(
            "/cashier-only",
            headers={"Authorization": f"Bearer {waiter_token}"},
        )
        assert resp.status_code == 403

        # Valid manager -> 200 on manager-only
        resp = await client.post(
            "/manager-only",
            headers={"Authorization": f"Bearer {manager_token}"},
        )
        assert resp.status_code == 200

        # Revoked JTI -> 401
        jti = decode_jwt_token(manager_token, expected_type="access", settings=settings).jti
        fake_redis.revoke(f"revoked_jti:{jti}")
        resp = await client.get("/me", headers={"Authorization": f"Bearer {manager_token}"})
        assert resp.status_code == 401
