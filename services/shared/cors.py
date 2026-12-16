"""Shared CORS origin normalization, policy constants, and middleware helpers (Day 14)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

DEFAULT_CORS_ORIGINS = (
    "https://localhost,https://127.0.0.1,http://localhost:5173,http://127.0.0.1:5173"
)

CORS_ALLOW_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
CORS_ALLOW_HEADERS: tuple[str, ...] = (
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "X-Request-ID",
    "Accept",
    "Origin",
)
CORS_EXPOSE_HEADERS: tuple[str, ...] = ("X-Request-ID", "Content-Disposition", "Retry-After")
CORS_MAX_AGE_SECONDS = 600


def normalize_origin(origin: str) -> str:
    """Normalize an Origin string by trimming whitespace, trailing slashes, and host case."""
    cleaned = origin.strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned == "*":
        return "*"

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    if scheme in {"http", "https"} and netloc and not parsed.query and not parsed.fragment:
        return f"{scheme}://{netloc}"
    return cleaned


def parse_cors_origins(raw: str) -> list[str]:
    """Parse a comma-separated CORS_ORIGINS string into normalized unique entries."""
    seen: set[str] = set()
    origins: list[str] = []
    for part in raw.split(","):
        normalized = normalize_origin(part)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        origins.append(normalized)
    return origins


def is_origin_allowed(
    origin: str,
    *,
    allowed_origins: Sequence[str],
    allowed_origin_regex: str | None = None,
    request_host: str | None = None,
) -> bool:
    """Return True when `origin` matches configured origins, optional regex, or same Host."""
    normalized = normalize_origin(origin)
    if not normalized or normalized.lower() == "null":
        return False

    normalized_allowlist = [normalize_origin(item) for item in allowed_origins if item.strip()]
    if "*" in normalized_allowlist or normalized in normalized_allowlist:
        return True

    if isinstance(allowed_origin_regex, str) and allowed_origin_regex.strip():
        try:
            if re.fullmatch(allowed_origin_regex.strip(), normalized):
                return True
        except re.error:
            pass

    if isinstance(request_host, str) and request_host.strip():
        parsed = urlsplit(normalized)
        origin_scheme = parsed.scheme.lower()
        origin_netloc = parsed.netloc.lower()
        host_clean = request_host.strip().split(",")[0].strip().lower()
        if origin_scheme in {"http", "https"} and origin_netloc and host_clean:
            if origin_netloc == host_clean:
                return True
            if origin_scheme == "https" and (
                (origin_netloc == f"{host_clean}:443") or (f"{origin_netloc}:443" == host_clean)
            ):
                return True
            if origin_scheme == "http" and (
                (origin_netloc == f"{host_clean}:80") or (f"{origin_netloc}:80" == host_clean)
            ):
                return True

    return False


def configure_cors(application: FastAPI, settings: Any) -> None:
    """Attach a unified FastAPI CORSMiddleware using the shared Day 14 policy."""
    raw_origins = getattr(settings, "cors_origin_list", None)
    if isinstance(raw_origins, Sequence) and not isinstance(raw_origins, str | bytes):
        allow_origins = [normalize_origin(str(item)) for item in raw_origins if str(item).strip()]
    else:
        allow_origins = parse_cors_origins(
            str(getattr(settings, "cors_origins", DEFAULT_CORS_ORIGINS))
        )

    raw_regex = getattr(settings, "cors_origin_regex", None)
    allow_origin_regex = (
        raw_regex.strip() if isinstance(raw_regex, str) and raw_regex.strip() else None
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_origin_regex=allow_origin_regex,
        allow_credentials=True,
        allow_methods=list(CORS_ALLOW_METHODS),
        allow_headers=list(CORS_ALLOW_HEADERS),
        expose_headers=list(CORS_EXPOSE_HEADERS),
        max_age=CORS_MAX_AGE_SECONDS,
    )
