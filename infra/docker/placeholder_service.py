"""Minimal FastAPI + WebSocket upstream placeholder for Day 03 Nginx routing verification.

Run via `docker compose --profile placeholders up -d --build` to confirm that
Nginx TLS 1.3 routes every `/api/v1/*` prefix and `WSS /ws` to its intended
microservice upstream cleanly before Day 04 real services are scaffolded.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect

SERVICE_NAME = os.getenv("SERVICE_NAME", "placeholder-service")
SERVICE_PORT = int(os.getenv("SERVICE_PORT", "8000"))
HEALTH_PREFIX = os.getenv("HEALTH_PREFIX", "").rstrip("/")

app = FastAPI(title=f"{SERVICE_NAME} (Day 03 Placeholder)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@app.get("/healthz")
@app.get(f"{HEALTH_PREFIX}/healthz" if HEALTH_PREFIX else "/_healthz")
async def healthz() -> dict[str, object]:
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "port": SERVICE_PORT,
        "placeholder": True,
        "timestamp": _now_iso(),
    }


@app.get("/readyz")
@app.get(f"{HEALTH_PREFIX}/readyz" if HEALTH_PREFIX else "/_readyz")
async def readyz() -> dict[str, object]:
    return {
        "status": "ready",
        "service": SERVICE_NAME,
        "port": SERVICE_PORT,
        "placeholder": True,
        "timestamp": _now_iso(),
    }


@app.websocket("/ws")
async def websocket_placeholder(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.send_json(
        {
            "event": "connected",
            "service": SERVICE_NAME,
            "placeholder": True,
            "query": dict(websocket.query_params),
            "timestamp": _now_iso(),
        }
    )
    try:
        while True:
            payload = await websocket.receive_text()
            await websocket.send_json(
                {
                    "event": "echo",
                    "service": SERVICE_NAME,
                    "received": payload,
                    "timestamp": _now_iso(),
                }
            )
    except WebSocketDisconnect:
        return


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
async def catch_all(full_path: str, request: Request) -> dict[str, object]:
    return {
        "status": "routed",
        "service": SERVICE_NAME,
        "port": SERVICE_PORT,
        "placeholder": True,
        "method": request.method,
        "path": f"/{full_path}",
        "query": dict(request.query_params),
        "forwarded_proto": request.headers.get("x-forwarded-proto"),
        "request_id": request.headers.get("x-request-id"),
    }
