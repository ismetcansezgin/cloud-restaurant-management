"""Unit tests for Day 09 Nginx WSS TLS 1.3 proxy hardening and RFC 6455 verification helpers."""

from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest
from scripts.verify_nginx_routing import (
    compute_ws_accept_key,
    decode_ws_frame,
    encode_client_ws_frame,
)

ROOT_DIR = Path(__file__).resolve().parents[2]
NGINX_CONF = ROOT_DIR / "infra" / "nginx" / "nginx.conf"


def _extract_location_block(nginx_text: str, location_header: str) -> str:
    pattern = re.compile(
        re.escape(location_header) + r"\s*\{(?P<body>[^}]*)\}",
        re.MULTILINE,
    )
    match = pattern.search(nginx_text)
    assert match is not None, f"Could not find Nginx location block {location_header!r}"
    return match.group("body")


def test_nginx_ws_location_hardens_tls13_upgrade_and_long_lived_timeouts() -> None:
    nginx_text = NGINX_CONF.read_text(encoding="utf-8")

    # Connection upgrade map + strict TLS 1.3
    assert "map $http_upgrade $connection_upgrade" in nginx_text
    assert "ssl_protocols       TLSv1.3;" in nginx_text

    ws_block = _extract_location_block(nginx_text, "location ^~ /ws")
    expected_directives = (
        "http://realtime-gateway:8005",
        "proxy_pass $upstream_ws;",
        "proxy_http_version 1.1;",
        "proxy_set_header Upgrade           $http_upgrade;",
        "proxy_set_header Connection        $connection_upgrade;",
        "proxy_set_header X-Forwarded-Proto $scheme;",
        "proxy_set_header X-Forwarded-Host  $host;",
        "proxy_set_header X-Forwarded-Port  $server_port;",
        "proxy_buffering         off;",
        "proxy_request_buffering off;",
        "proxy_cache             off;",
        "proxy_socket_keepalive  on;",
        "proxy_connect_timeout   5s;",
        "proxy_read_timeout      3600s;",
        "proxy_send_timeout      3600s;",
    )
    for directive in expected_directives:
        assert directive in ws_block, f"Missing WSS directive {directive!r} in /ws block"


def test_rfc6455_accept_key_matches_standard_test_vector() -> None:
    # RFC 6455 §1.3 canonical test vector
    assert compute_ws_accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def test_rfc6455_frame_codec_roundtrip_short_extended_and_close_frames() -> None:
    mask = b"\x37\xfa\x21\x3d"

    # Short text frame (< 126 bytes)
    short_payload = b'{"type":"ping"}'
    short_frame = encode_client_ws_frame(short_payload, opcode=0x1, mask_key=mask)
    opcode, decoded, remainder = decode_ws_frame(short_frame + b"tail")
    assert opcode == 0x1
    assert decoded == short_payload
    assert remainder == b"tail"

    # Extended 16-bit payload frame (>= 126 bytes)
    medium_payload = b"A" * 300
    medium_frame = encode_client_ws_frame(medium_payload, opcode=0x1, mask_key=mask)
    opcode, decoded, remainder = decode_ws_frame(medium_frame)
    assert opcode == 0x1
    assert decoded == medium_payload
    assert remainder == b""

    # Unmasked server-to-client text frame
    server_payload = b'{"type":"pong","timestamp":"2026-12-11T12:00:00Z"}'
    server_frame = bytes([0x81, len(server_payload)]) + server_payload
    opcode, decoded, remainder = decode_ws_frame(server_frame)
    assert opcode == 0x1
    assert decoded == server_payload
    assert remainder == b""

    # Close frame (1000 Normal Closure)
    close_payload = struct.pack("!H", 1000)
    close_frame = encode_client_ws_frame(close_payload, opcode=0x8, mask_key=mask)
    opcode, decoded, remainder = decode_ws_frame(close_frame)
    assert opcode == 0x8
    assert struct.unpack("!H", decoded)[0] == 1000
    assert remainder == b""

    # Truncated frame raises ValueError
    with pytest.raises(ValueError):
        decode_ws_frame(short_frame[:-2])
    with pytest.raises(ValueError):
        encode_client_ws_frame(b"hi", mask_key=b"12")
