"""Password hashing (Argon2id), JWT issuance/verification, and signed QR table tokens."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from jwt import ExpiredSignatureError
from jwt import InvalidTokenError as PyJWTInvalidTokenError
from pydantic import BaseModel, Field, ValidationError, model_validator

from .config import BaseServiceSettings, get_settings
from .models import UserRole

_PASSWORD_HASHER = PasswordHasher()


class TokenError(Exception):
    """Base error raised when a JWT or signed QR token fails validation."""


class TokenExpiredError(TokenError):
    """Raised when a token has passed its expiration timestamp."""


class InvalidTokenError(TokenError):
    """Raised when a token signature, type, or payload is invalid."""


class TokenPayload(BaseModel):
    """Validated staff JWT claims defined in docs/api-contract.md §3.2."""

    sub: UUID
    tenant_id: UUID
    role: UserRole
    type: Literal["access", "refresh"]
    jti: str
    iat: int
    exp: int


class QRTokenPayload(BaseModel):
    """Validated rotatable table QR token claims defined in docs/api-contract.md §4.3."""

    typ: Literal["table_qr"]
    tenant_id: UUID
    table_id: UUID
    table_number: int = Field(ge=1)
    qr_version: int = Field(ge=1)
    iat: int
    exp: int

    @model_validator(mode="after")
    def _validate_exp_after_iat(self) -> QRTokenPayload:
        if self.exp <= self.iat:
            raise ValueError("QR token exp must be strictly greater than iat.")
        return self


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password using memory-hard Argon2id."""
    return _PASSWORD_HASHER.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against a stored Argon2id hash."""
    if not plain_password or not password_hash:
        return False
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, plain_password))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    """Return True if an Argon2id hash should be upgraded to current parameters."""
    try:
        return bool(_PASSWORD_HASHER.check_needs_rehash(password_hash))
    except InvalidHashError:
        return True


def _build_staff_token(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole | str,
    token_type: Literal["access", "refresh"],
    expires_delta: timedelta,
    settings: BaseServiceSettings,
) -> str:
    now = datetime.now(UTC)
    iat = int(now.timestamp())
    exp = int((now + expires_delta).timestamp())
    role_value = role.value if isinstance(role, UserRole) else UserRole(role).value
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "role": role_value,
        "type": token_type,
        "jti": str(uuid4()),
        "iat": iat,
        "exp": exp,
    }
    return str(
        jwt.encode(
            payload,
            settings.jwt_secret_key,
            algorithm=settings.jwt_algorithm,
        )
    )


def create_access_token(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole | str,
    settings: BaseServiceSettings | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    """Issue a signed short-lived staff access JWT."""
    cfg = settings or get_settings()
    ttl = expires_delta or timedelta(minutes=cfg.jwt_access_token_expire_minutes)
    return _build_staff_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        token_type="access",
        expires_delta=ttl,
        settings=cfg,
    )


def create_refresh_token(
    *,
    user_id: UUID,
    tenant_id: UUID,
    role: UserRole | str,
    settings: BaseServiceSettings | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    """Issue a signed refresh JWT for obtaining new access tokens."""
    cfg = settings or get_settings()
    ttl = expires_delta or timedelta(days=cfg.jwt_refresh_token_expire_days)
    return _build_staff_token(
        user_id=user_id,
        tenant_id=tenant_id,
        role=role,
        token_type="refresh",
        expires_delta=ttl,
        settings=cfg,
    )


def decode_jwt_token(
    token: str,
    *,
    expected_type: Literal["access", "refresh"] = "access",
    settings: BaseServiceSettings | None = None,
) -> TokenPayload:
    """Decode and validate a staff JWT against signature, algorithm, expiry, and token type."""
    cfg = settings or get_settings()
    try:
        raw_payload = jwt.decode(
            token,
            cfg.jwt_secret_key,
            algorithms=[cfg.jwt_algorithm],
            options={"require": ["sub", "tenant_id", "role", "type", "jti", "iat", "exp"]},
        )
    except ExpiredSignatureError as exc:
        raise TokenExpiredError("Token has expired.") from exc
    except PyJWTInvalidTokenError as exc:
        raise InvalidTokenError("Invalid authentication token.") from exc

    try:
        parsed = TokenPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise InvalidTokenError("Malformed authentication token claims.") from exc

    if parsed.type != expected_type:
        raise InvalidTokenError(f"Expected '{expected_type}' token.")

    return parsed


def create_qr_token(
    *,
    tenant_id: UUID,
    table_id: UUID,
    table_number: int,
    qr_version: int = 1,
    settings: BaseServiceSettings | None = None,
    expires_delta: timedelta | None = None,
) -> str:
    """Issue a signed rotatable table QR token scoped to tenant, table, and qr_version."""
    cfg = settings or get_settings()
    ttl = expires_delta or timedelta(days=cfg.qr_token_expire_days)
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "typ": "table_qr",
        "tenant_id": str(tenant_id),
        "table_id": str(table_id),
        "table_number": table_number,
        "qr_version": qr_version,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
    }
    return str(
        jwt.encode(
            payload,
            cfg.qr_token_secret_key,
            algorithm=cfg.jwt_algorithm,
        )
    )


def decode_qr_token(
    token: str,
    *,
    settings: BaseServiceSettings | None = None,
) -> QRTokenPayload:
    """Decode and validate a signed table QR token without trusting raw caller inputs."""
    cfg = settings or get_settings()
    if not token or not token.strip() or len(token) > cfg.qr_max_token_length:
        raise InvalidTokenError("Invalid table QR token.")
    try:
        raw_payload = jwt.decode(
            token,
            cfg.qr_token_secret_key,
            algorithms=[cfg.jwt_algorithm],
            options={
                "require": [
                    "typ",
                    "tenant_id",
                    "table_id",
                    "table_number",
                    "qr_version",
                    "iat",
                    "exp",
                ]
            },
        )
    except ExpiredSignatureError as exc:
        raise TokenExpiredError("Table QR token has expired.") from exc
    except PyJWTInvalidTokenError as exc:
        raise InvalidTokenError("Invalid table QR token.") from exc

    try:
        return QRTokenPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise InvalidTokenError("Malformed table QR token claims.") from exc
