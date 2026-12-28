"""Day 25 unit tests for Ingress TLS 1.3 verification via `openssl s_client -tls1_3` (NFR-5)."""

from __future__ import annotations

import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts.verify_ingress_tls13 import (
    DEFAULT_CONTROLLER_PATCH,
    DEFAULT_INGRESS_MANIFEST,
    RFC8446_TLS13_CIPHERS,
    audit_k8s_ingress_tls13_manifests,
    find_openssl_binary,
    parse_openssl_s_client_output,
    render_markdown_evidence,
    verify_openssl_tls12_rejected,
    verify_openssl_tls13,
    verify_python_ssl_tls13,
)

ROOT_DIR = Path(__file__).resolve().parents[2]


def test_static_k8s_ingress_tls13_audit_passes() -> None:
    """Real k8s/overlays/local/ Ingress and controller patch pass strict TLS 1.3 audit."""
    result = audit_k8s_ingress_tls13_manifests()
    assert result.ok is True, result.errors
    assert result.ingress_names == ("restaurant-api-spa-ingress", "restaurant-ws-ingress")
    assert result.controller_ssl_protocols == "TLSv1.3"
    assert result.hsts_enabled is True
    assert result.server_tokens_disabled is True


def test_static_k8s_ingress_audit_detects_weak_tls_and_missing_hsts(tmp_path: Path) -> None:
    """Audit fails loudly when TLS 1.2 is permitted, HSTS is dropped, or server-tokens enabled."""
    docs = list(yaml.safe_load_all(DEFAULT_INGRESS_MANIFEST.read_text(encoding="utf-8")))
    docs[0]["metadata"]["annotations"]["nginx.ingress.kubernetes.io/ssl-protocols"] = (
        "TLSv1.2 TLSv1.3"
    )
    docs[1]["metadata"]["annotations"]["nginx.ingress.kubernetes.io/hsts"] = "false"
    mutated_ingress = tmp_path / "ingress.yaml"
    mutated_ingress.write_text(yaml.safe_dump_all(docs), encoding="utf-8")

    patch_doc = yaml.safe_load(DEFAULT_CONTROLLER_PATCH.read_text(encoding="utf-8"))
    patch_doc["data"]["ssl-protocols"] = "TLSv1.2 TLSv1.3"
    patch_doc["data"]["server-tokens"] = "true"
    mutated_patch = tmp_path / "patch.yaml"
    mutated_patch.write_text(yaml.safe_dump(patch_doc), encoding="utf-8")

    result = audit_k8s_ingress_tls13_manifests(mutated_ingress, mutated_patch)
    assert result.ok is False
    joined = "\n".join(result.errors)
    assert "restaurant-api-spa-ingress: ssl-protocols must be 'TLSv1.3'" in joined
    assert "restaurant-ws-ingress: HSTS must be enabled" in joined
    assert "Controller patch: ssl-protocols must be 'TLSv1.3'" in joined
    assert "Controller patch: server-tokens must be 'false'" in joined


def test_openssl_s_client_output_parser_and_downgrade_rejection_logic() -> None:
    """Parser supports OpenSSL 3.x and 1.1.1 outputs and rejects TLS 1.2 / weak ciphers."""
    openssl3_out = (
        "subject=CN = localhost\n"
        "issuer=CN = localhost\n"
        "New, TLSv1.3, Cipher is TLS_AES_256_GCM_SHA384\n"
        "    Protocol  : TLSv1.3\n"
        "    Cipher    : TLS_AES_256_GCM_SHA384\n"
    )
    proto, cipher, subject, issuer = parse_openssl_s_client_output(openssl3_out)
    assert proto == "TLSv1.3"
    assert cipher == "TLS_AES_256_GCM_SHA384"
    assert subject == "CN = localhost"
    assert issuer == "CN = localhost"

    openssl11_out = "New, TLSv1.2, Cipher is ECDHE-RSA-AES128-GCM-SHA256\n"
    proto12, cipher12, _, _ = parse_openssl_s_client_output(openssl11_out)
    assert proto12 == "TLSv1.2"
    assert cipher12 == "ECDHE-RSA-AES128-GCM-SHA256"

    def _accept_tls12(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout=openssl11_out, stderr="")

    rej_fail = verify_openssl_tls12_rejected(
        "localhost", 443, openssl_bin="openssl", runner=_accept_tls12
    )
    assert rej_fail.rejected is False
    assert "accepted downgraded TLSv1.2" in rej_fail.reason

    def _reject_tls12(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [],
            1,
            stdout="New, (NONE), Cipher is (NONE)\n",
            stderr="SSL alert number 70: unsupported protocol",
        )

    rej_ok = verify_openssl_tls12_rejected(
        "localhost", 443, openssl_bin="openssl", runner=_reject_tls12
    )
    assert rej_ok.rejected is True


def test_openssl_runner_builds_exact_s_client_commands_and_handles_errors() -> None:
    """Runner invokes exact `-connect`, `-servername`, `-tls1_3`, `-tls1_2` flags with stdin Q."""
    captured: list[tuple[list[str], str | None]] = []

    def _fake_tls13(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((cmd, kwargs.get("input")))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=(
                "subject=CN=localhost\n"
                "New, TLSv1.3, Cipher is TLS_AES_128_GCM_SHA256\n"
                "    Protocol  : TLSv1.3\n"
                "    Cipher    : TLS_AES_128_GCM_SHA256\n"
            ),
            stderr="",
        )

    res = verify_openssl_tls13(
        "127.0.0.1",
        8443,
        sni="localhost",
        openssl_bin="openssl",
        runner=_fake_tls13,
    )
    assert res.protocol == "TLSv1.3"
    assert res.cipher == "TLS_AES_128_GCM_SHA256"
    assert captured == [
        (
            [
                "openssl",
                "s_client",
                "-connect",
                "127.0.0.1:8443",
                "-servername",
                "localhost",
                "-tls1_3",
            ],
            "Q\n",
        )
    ]

    def _weak_cipher(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="New, TLSv1.3, Cipher is NULL-SHA256\n",
            stderr="",
        )

    with pytest.raises(RuntimeError, match="not an approved RFC 8446"):
        verify_openssl_tls13("localhost", 443, openssl_bin="openssl", runner=_weak_cipher)

    def _downgraded(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="New, TLSv1.2, Cipher is ECDHE-RSA-AES128-GCM-SHA256\n",
            stderr="",
        )

    with pytest.raises(RuntimeError, match="Expected TLSv1.3"):
        verify_openssl_tls13("localhost", 443, openssl_bin="openssl", runner=_downgraded)


def test_real_openssl_s_client_tls13_against_ephemeral_loopback_server(tmp_path: Path) -> None:
    """Execute real `openssl s_client -tls1_3` & `-tls1_2` against a local TLS 1.3-only socket."""
    openssl_bin = find_openssl_binary()
    if openssl_bin is None:
        pytest.skip("OpenSSL binary not installed on host.")

    cert_path = tmp_path / "server.crt"
    key_path = tmp_path / "server.key"
    gen = subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert gen.returncode == 0, gen.stderr

    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.maximum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    port = int(sock.getsockname()[1])
    stop_event = threading.Event()

    def _serve() -> None:
        sock.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                with server_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                    tls_conn.settimeout(1.0)
                    try:
                        tls_conn.recv(64)
                    except (OSError, TimeoutError):
                        pass
            except (ssl.SSLError, OSError):
                conn.close()

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        hs = verify_openssl_tls13(
            "127.0.0.1",
            port,
            sni="localhost",
            openssl_bin=openssl_bin,
            timeout_seconds=10.0,
        )
        assert hs.protocol == "TLSv1.3"
        assert hs.cipher in RFC8446_TLS13_CIPHERS

        rej = verify_openssl_tls12_rejected(
            "127.0.0.1",
            port,
            sni="localhost",
            openssl_bin=openssl_bin,
            timeout_seconds=10.0,
        )
        assert rej.rejected is True, rej.raw_output

        py_check = verify_python_ssl_tls13("127.0.0.1", port, sni="localhost", timeout_seconds=5.0)
        assert py_check.protocol == "TLSv1.3"
        assert py_check.cipher in RFC8446_TLS13_CIPHERS
        assert py_check.tls12_rejected is True
    finally:
        stop_event.set()
        sock.close()
        thread.join(timeout=2.0)


def test_cli_static_only_and_markdown_evidence_rendering() -> None:
    """Verify `--static-only` CLI exit code 0 and Markdown evidence formatting."""
    proc = subprocess.run(
        [sys.executable, str(ROOT_DIR / "scripts" / "verify_ingress_tls13.py"), "--static-only"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "PASS" in proc.stdout
    assert "TLSv1.3" in proc.stdout

    audit = audit_k8s_ingress_tls13_manifests()
    md = render_markdown_evidence(audit=audit)
    assert "Ingress TLS 1.3 Verification Evidence" in md
    assert "`PASS`" in md
    assert "restaurant-api-spa-ingress" in md
    assert "restaurant-ws-ingress" in md
