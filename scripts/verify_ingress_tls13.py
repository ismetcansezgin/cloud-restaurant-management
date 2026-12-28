#!/usr/bin/env python3
"""Kubernetes Ingress TLS 1.3 verification script using `openssl s_client -tls1_3` (Day 25, NFR-5).

Validates:
1. Static audit of `k8s/overlays/local/ingress.yaml` and `ingress-nginx-tls13-patch.yaml`:
   strict `TLSv1.3`, HSTS (`max-age=31536000; includeSubDomains`), forced SSL redirect,
   `server-tokens: "false"`, and expected TLS secret binding.
2. Live negotiation via `openssl s_client -connect <host>:<port> -servername <sni> -tls1_3`,
   confirming negotiated protocol is `TLSv1.3` with an RFC 8446 cipher suite.
3. Live downgrade rejection via `openssl s_client -connect <host>:<port> -servername <sni> -tls1_2`.
4. Python `ssl.SSLContext` cross-check for both TLS 1.3 acceptance and TLS 1.2 rejection.
"""

from __future__ import annotations

import argparse
import re
import shutil
import socket
import ssl
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parents[1]
DEFAULT_INGRESS_MANIFEST = ROOT_DIR / "k8s" / "overlays" / "local" / "ingress.yaml"
DEFAULT_CONTROLLER_PATCH = (
    ROOT_DIR / "k8s" / "overlays" / "local" / "ingress-nginx-tls13-patch.yaml"
)

RFC8446_TLS13_CIPHERS: frozenset[str] = frozenset(
    {
        "TLS_AES_256_GCM_SHA384",
        "TLS_AES_128_GCM_SHA256",
        "TLS_CHACHA20_POLY1305_SHA256",
        "TLS_AES_128_CCM_SHA256",
        "TLS_AES_128_CCM_8_SHA256",
    }
)

_WINDOWS_OPENSSL_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
    Path(r"C:\Program Files\Git\mingw64\bin\openssl.exe"),
    Path(r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe"),
)

_PROTOCOL_RE = re.compile(r"^\s*Protocol\s*:\s*(\S+)", re.MULTILINE)
_CIPHER_COLON_RE = re.compile(r"^\s*Cipher\s*:\s*(\S+)", re.MULTILINE)
_NEW_HANDSHAKE_RE = re.compile(r"New,\s*(TLSv1\.\d),\s*Cipher is\s*(\S+)")
_SUBJECT_RE = re.compile(r"^\s*subject=(.+)$", re.MULTILINE)
_ISSUER_RE = re.compile(r"^\s*issuer=(.+)$", re.MULTILINE)

_TLS12_REJECTION_PATTERNS: tuple[str, ...] = (
    "unsupported protocol",
    "protocol version",
    "handshake failure",
    "no protocols available",
    "alert protocol version",
    "cipher is (none)",
)


@dataclass(frozen=True, slots=True)
class OpenSslHandshakeResult:
    """Parsed outcome of a live `openssl s_client -tls1_3` handshake."""

    host: str
    port: int
    sni: str
    protocol: str
    cipher: str
    subject: str | None
    issuer: str | None
    command: tuple[str, ...]
    raw_output: str


@dataclass(frozen=True, slots=True)
class Tls12RejectionResult:
    """Outcome of a live `openssl s_client -tls1_2` downgrade probe."""

    rejected: bool
    reason: str
    command: tuple[str, ...]
    raw_output: str


@dataclass(frozen=True, slots=True)
class IngressTlsAuditResult:
    """Static audit outcome for Kubernetes Ingress TLS 1.3 manifests."""

    ingress_names: tuple[str, ...]
    controller_ssl_protocols: str | None
    hsts_enabled: bool
    server_tokens_disabled: bool
    errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True, slots=True)
class PythonSslCheckResult:
    """Cross-verification result using Python's stdlib `ssl` module."""

    protocol: str
    cipher: str
    tls12_rejected: bool


def find_openssl_binary() -> str | None:
    """Locate an `openssl` executable on PATH or standard Windows install locations."""
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in _WINDOWS_OPENSSL_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    return None


def audit_k8s_ingress_tls13_manifests(
    ingress_manifest: Path = DEFAULT_INGRESS_MANIFEST,
    controller_patch: Path = DEFAULT_CONTROLLER_PATCH,
) -> IngressTlsAuditResult:
    """Audit Kubernetes Ingress and controller ConfigMap patch for strict TLS 1.3 enforcement."""
    errors: list[str] = []
    ingress_names: list[str] = []
    expected_ingresses = {"restaurant-api-spa-ingress", "restaurant-ws-ingress"}

    if not ingress_manifest.is_file():
        return IngressTlsAuditResult(
            ingress_names=(),
            controller_ssl_protocols=None,
            hsts_enabled=False,
            server_tokens_disabled=False,
            errors=(f"Ingress manifest not found: {ingress_manifest}",),
        )

    docs = [
        doc
        for doc in yaml.safe_load_all(ingress_manifest.read_text(encoding="utf-8"))
        if doc is not None
    ]
    by_name: dict[str, dict[str, Any]] = {}
    for doc in docs:
        if doc.get("kind") == "Ingress":
            name = str(doc.get("metadata", {}).get("name", ""))
            by_name[name] = doc
            ingress_names.append(name)

    missing = expected_ingresses - set(by_name)
    if missing:
        errors.append(f"Missing expected Ingress resource(s): {sorted(missing)}")

    all_hsts_ok = True
    for name in sorted(expected_ingresses & set(by_name)):
        ing = by_name[name]
        ann = ing.get("metadata", {}).get("annotations", {}) or {}
        if ann.get("nginx.ingress.kubernetes.io/ssl-protocols") != "TLSv1.3":
            errors.append(
                f"Ingress {name}: ssl-protocols must be 'TLSv1.3', "
                f"got {ann.get('nginx.ingress.kubernetes.io/ssl-protocols')!r}"
            )
        for key in ("ssl-redirect", "force-ssl-redirect"):
            full_key = f"nginx.ingress.kubernetes.io/{key}"
            if ann.get(full_key) != "true":
                errors.append(f"Ingress {name}: {full_key} must be 'true'")
        hsts_ok = (
            ann.get("nginx.ingress.kubernetes.io/hsts") == "true"
            and ann.get("nginx.ingress.kubernetes.io/hsts-max-age") == "31536000"
            and ann.get("nginx.ingress.kubernetes.io/hsts-include-subdomains") == "true"
        )
        if not hsts_ok:
            all_hsts_ok = False
            errors.append(
                f"Ingress {name}: HSTS must be enabled with max-age=31536000 and includeSubDomains"
            )
        tls_entries = ing.get("spec", {}).get("tls")
        expected_tls = [{"hosts": ["localhost"], "secretName": "restaurant-tls-cert"}]
        if tls_entries != expected_tls:
            errors.append(f"Ingress {name}: unexpected spec.tls configuration: {tls_entries!r}")

    controller_protocols: str | None = None
    controller_hsts = False
    server_tokens_disabled = False

    if not controller_patch.is_file():
        errors.append(f"Controller ConfigMap patch not found: {controller_patch}")
    else:
        patch_doc = yaml.safe_load(controller_patch.read_text(encoding="utf-8")) or {}
        data = patch_doc.get("data", {}) or {}
        controller_protocols = data.get("ssl-protocols")
        if controller_protocols != "TLSv1.3":
            errors.append(
                f"Controller patch: ssl-protocols must be 'TLSv1.3', got {controller_protocols!r}"
            )
        controller_hsts = (
            data.get("hsts") == "true"
            and data.get("hsts-max-age") == "31536000"
            and data.get("hsts-include-subdomains") == "true"
        )
        if not controller_hsts:
            errors.append(
                "Controller patch: HSTS must be enabled with max-age=31536000 and includeSubDomains"
            )
        server_tokens_disabled = data.get("server-tokens") == "false"
        if not server_tokens_disabled:
            errors.append("Controller patch: server-tokens must be 'false'")

    return IngressTlsAuditResult(
        ingress_names=tuple(sorted(ingress_names)),
        controller_ssl_protocols=controller_protocols,
        hsts_enabled=all_hsts_ok and controller_hsts,
        server_tokens_disabled=server_tokens_disabled,
        errors=tuple(errors),
    )


def parse_openssl_s_client_output(
    output: str,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Extract `(protocol, cipher, subject, issuer)` from OpenSSL 1.1.1 / 3.x s_client output."""
    protocol: str | None = None
    cipher: str | None = None

    new_match = _NEW_HANDSHAKE_RE.search(output)
    if new_match:
        protocol = new_match.group(1)
        if new_match.group(2) != "(NONE)":
            cipher = new_match.group(2)

    proto_match = _PROTOCOL_RE.search(output)
    if proto_match:
        protocol = proto_match.group(1)

    cipher_match = _CIPHER_COLON_RE.search(output)
    if cipher_match and cipher_match.group(1) not in {"0000", "(NONE)"}:
        cipher = cipher_match.group(1)

    subject_match = _SUBJECT_RE.search(output)
    issuer_match = _ISSUER_RE.search(output)
    subject = subject_match.group(1).strip() if subject_match else None
    issuer = issuer_match.group(1).strip() if issuer_match else None
    return protocol, cipher, subject, issuer


def _resolve_openssl(openssl_bin: str | None) -> str:
    resolved = openssl_bin or find_openssl_binary()
    if not resolved:
        raise FileNotFoundError("OpenSSL binary not found on PATH or standard install locations.")
    return resolved


def verify_openssl_tls13(
    host: str,
    port: int,
    *,
    sni: str | None = None,
    timeout_seconds: float = 10.0,
    openssl_bin: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> OpenSslHandshakeResult:
    """Run `openssl s_client -tls1_3` and assert strict TLSv1.3 + RFC 8446 cipher negotiation."""
    binary = _resolve_openssl(openssl_bin)
    sni_host = sni or host
    cmd = (
        binary,
        "s_client",
        "-connect",
        f"{host}:{port}",
        "-servername",
        sni_host,
        "-tls1_3",
    )
    proc = runner(
        list(cmd),
        input="Q\n",
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    protocol, cipher, subject, issuer = parse_openssl_s_client_output(combined)
    if protocol != "TLSv1.3":
        raise RuntimeError(
            f"Expected TLSv1.3 negotiation via openssl s_client, got protocol={protocol!r} "
            f"(exit={proc.returncode})."
        )
    if cipher not in RFC8446_TLS13_CIPHERS:
        raise RuntimeError(
            f"Negotiated cipher {cipher!r} is not an approved RFC 8446 TLS 1.3 cipher suite."
        )
    return OpenSslHandshakeResult(
        host=host,
        port=port,
        sni=sni_host,
        protocol=protocol,
        cipher=cipher,
        subject=subject,
        issuer=issuer,
        command=cmd,
        raw_output=combined,
    )


def verify_openssl_tls12_rejected(
    host: str,
    port: int,
    *,
    sni: str | None = None,
    timeout_seconds: float = 10.0,
    openssl_bin: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> Tls12RejectionResult:
    """Run `openssl s_client -tls1_2` and verify the server rejects TLS 1.2 downgrades."""
    binary = _resolve_openssl(openssl_bin)
    sni_host = sni or host
    cmd = (
        binary,
        "s_client",
        "-connect",
        f"{host}:{port}",
        "-servername",
        sni_host,
        "-tls1_2",
    )
    proc = runner(
        list(cmd),
        input="Q\n",
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
        check=False,
    )
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    protocol, cipher, _, _ = parse_openssl_s_client_output(combined)
    lowered = combined.lower()

    if protocol == "TLSv1.2" and cipher is not None:
        return Tls12RejectionResult(
            rejected=False,
            reason=f"Server accepted downgraded TLSv1.2 handshake with cipher {cipher}.",
            command=cmd,
            raw_output=combined,
        )

    for pattern in _TLS12_REJECTION_PATTERNS:
        if pattern in lowered:
            return Tls12RejectionResult(
                rejected=True,
                reason=f"Rejected TLSv1.2 handshake ({pattern}).",
                command=cmd,
                raw_output=combined,
            )

    if proc.returncode != 0 and protocol is None:
        return Tls12RejectionResult(
            rejected=True,
            reason=f"TLSv1.2 handshake failed cleanly (exit={proc.returncode}).",
            command=cmd,
            raw_output=combined,
        )

    return Tls12RejectionResult(
        rejected=False,
        reason=(
            f"Unable to confirm TLSv1.2 rejection (exit={proc.returncode}, "
            f"protocol={protocol!r}, cipher={cipher!r})."
        ),
        command=cmd,
        raw_output=combined,
    )


def verify_python_ssl_tls13(
    host: str,
    port: int,
    *,
    sni: str | None = None,
    timeout_seconds: float = 10.0,
) -> PythonSslCheckResult:
    """Cross-check TLS 1.3 acceptance and TLS 1.2 rejection using Python's stdlib `ssl`."""
    sni_host = sni or host

    ctx13 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx13.check_hostname = False
    ctx13.verify_mode = ssl.CERT_NONE
    ctx13.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx13.maximum_version = ssl.TLSVersion.TLSv1_3
    with socket.create_connection((host, port), timeout=timeout_seconds) as raw_sock:
        with ctx13.wrap_socket(raw_sock, server_hostname=sni_host) as tls_sock:
            proto = tls_sock.version()
            cipher_tuple = tls_sock.cipher()
            cipher_name = cipher_tuple[0] if cipher_tuple else ""
    if proto != "TLSv1.3":
        raise RuntimeError(f"Python ssl expected TLSv1.3, got {proto!r}.")
    if cipher_name not in RFC8446_TLS13_CIPHERS:
        raise RuntimeError(f"Python ssl cipher {cipher_name!r} is not an RFC 8446 TLS 1.3 cipher.")

    tls12_rejected = False
    ctx12 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx12.check_hostname = False
    ctx12.verify_mode = ssl.CERT_NONE
    ctx12.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx12.maximum_version = ssl.TLSVersion.TLSv1_2
    try:
        with socket.create_connection((host, port), timeout=timeout_seconds) as raw_sock:
            with ctx12.wrap_socket(raw_sock, server_hostname=sni_host):
                tls12_rejected = False
    except (ssl.SSLError, OSError):
        tls12_rejected = True

    if not tls12_rejected:
        raise RuntimeError("Python ssl downgrade check failed: server accepted TLSv1.2.")

    return PythonSslCheckResult(
        protocol=proto,
        cipher=cipher_name,
        tls12_rejected=tls12_rejected,
    )


def render_markdown_evidence(
    *,
    audit: IngressTlsAuditResult,
    handshake: OpenSslHandshakeResult | None = None,
    tls12_check: Tls12RejectionResult | None = None,
    py_ssl: PythonSslCheckResult | None = None,
) -> str:
    """Format verification results as a concise Markdown evidence block."""
    timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    lines = [
        "### Ingress TLS 1.3 Verification Evidence (`NFR-5`)",
        f"- **Timestamp (UTC):** `{timestamp}`",
        f"- **Manifest Audit:** `{'PASS' if audit.ok else 'FAIL'}` "
        f"(Ingresses: `{', '.join(audit.ingress_names)}`, "
        f"Controller `ssl-protocols`: `{audit.controller_ssl_protocols}`, "
        f"HSTS: `{audit.hsts_enabled}`, `server-tokens: false`: `{audit.server_tokens_disabled}`)",
    ]
    if audit.errors:
        for err in audit.errors:
            lines.append(f"  - Error: {err}")
    if handshake is not None:
        cmd_str = " ".join(handshake.command)
        lines.extend(
            [
                f"- **OpenSSL Command:** `{cmd_str}`",
                f"- **Negotiated Protocol:** `{handshake.protocol}`",
                f"- **Negotiated Cipher:** `{handshake.cipher}`",
            ]
        )
        if handshake.subject:
            lines.append(f"- **Certificate Subject:** `{handshake.subject}`")
    if tls12_check is not None:
        lines.append(
            f"- **TLS 1.2 Downgrade Rejected:** `{tls12_check.rejected}` ({tls12_check.reason})"
        )
    if py_ssl is not None:
        lines.append(
            f"- **Python SSL Cross-Check:** `{py_ssl.protocol}` / `{py_ssl.cipher}` "
            f"(TLS 1.2 rejected: `{py_ssl.tls12_rejected}`)"
        )
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Kubernetes Ingress TLS 1.3 negotiation using openssl s_client -tls1_3."
    )
    parser.add_argument(
        "--static-only",
        action="store_true",
        help="Audit Kubernetes Ingress TLS 1.3 manifests without opening a network socket.",
    )
    parser.add_argument("--host", default="localhost", help="Target host (default: localhost).")
    parser.add_argument("--port", type=int, default=443, help="Target port (default: 443).")
    parser.add_argument("--sni", default=None, help="TLS SNI servername (default: matches --host).")
    parser.add_argument(
        "--timeout", type=float, default=10.0, help="Handshake timeout in seconds (default: 10)."
    )
    parser.add_argument(
        "--markdown-out",
        type=Path,
        default=None,
        help="Optional output path to write Markdown verification evidence.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning 0 when all checks pass, 1 otherwise."""
    args = _build_parser().parse_args(argv)
    audit = audit_k8s_ingress_tls13_manifests()
    if not audit.ok:
        print(render_markdown_evidence(audit=audit), end="", file=sys.stderr)
        return 1

    handshake: OpenSslHandshakeResult | None = None
    tls12_check: Tls12RejectionResult | None = None
    py_ssl: PythonSslCheckResult | None = None

    if not args.static_only:
        try:
            handshake = verify_openssl_tls13(
                args.host,
                args.port,
                sni=args.sni,
                timeout_seconds=args.timeout,
            )
            tls12_check = verify_openssl_tls12_rejected(
                args.host,
                args.port,
                sni=args.sni,
                timeout_seconds=args.timeout,
            )
            if not tls12_check.rejected:
                print(
                    render_markdown_evidence(
                        audit=audit,
                        handshake=handshake,
                        tls12_check=tls12_check,
                    ),
                    end="",
                    file=sys.stderr,
                )
                return 1
            py_ssl = verify_python_ssl_tls13(
                args.host,
                args.port,
                sni=args.sni,
                timeout_seconds=args.timeout,
            )
        except Exception as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 1

    report = render_markdown_evidence(
        audit=audit,
        handshake=handshake,
        tls12_check=tls12_check,
        py_ssl=py_ssl,
    )
    if args.markdown_out is not None:
        args.markdown_out.parent.mkdir(parents=True, exist_ok=True)
        args.markdown_out.write_text(report, encoding="utf-8")
    print(f"PASS\n{report}", end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
