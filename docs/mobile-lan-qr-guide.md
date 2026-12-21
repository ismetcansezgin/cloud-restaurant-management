# Mobile LAN Access Guide for Customer QR Self-Ordering (Day 18)

**Target URL:** `https://<local-ip>/qr/:token`  
**Supported Browsers:** iOS Safari (iPhone) & Android Chrome (zero app install, `NFR-12`)  
**Related Requirements:** `FR-4`, `FR-6`, `US-3`, `NFR-5`, `NFR-10`, `NFR-12`  
**Verification Tool:** [`scripts/verify_mobile_lan_qr.py`](../scripts/verify_mobile_lan_qr.py)

---

## 1. Quick Start on Local Wi-Fi / LAN

1. **Find your host machine's LAN IP** (same Wi-Fi network as the smartphone):
   - **Windows PowerShell:** `python scripts/verify_mobile_lan_qr.py --static-only` (prints detected LAN IP) or `ipconfig`
   - **macOS / Linux:** `ipconfig getifaddr en0` or `hostname -I`

2. **Start the full stack with your `LAN_IP`:**
   ```bash
   # Linux / macOS
   LAN_IP=192.168.1.42 docker compose up -d --build

   # Windows PowerShell
   $env:LAN_IP="192.168.1.42"; docker compose up -d --build
   ```
   - `infra/nginx/10-generate-self-signed-cert.sh` automatically adds `IP:<LAN_IP>` to the TLS 1.3 certificate SAN (and regenerates the certificate automatically if `LAN_IP` or `EXTRA_CERT_SAN` changes).
   - The certificate includes iOS 13+ required X.509 extensions (`basicConstraints=critical,CA:FALSE`, `keyUsage=digitalSignature,keyEncipherment`, `extendedKeyUsage=serverAuth`, 365-day validity).
   - `docker-compose.yml` binds Nginx ports `80` and `443` on all interfaces (`0.0.0.0`) and configures RFC-1918 `CORS_ORIGIN_REGEX` so private LAN HTTPS origins (`192.168.x.x`, `10.x.x.x`, `172.16–31.x.x`) work seamlessly while untrusted external origins remain rejected.
   - The built Frontend SPA (`frontend/src/lib/env.ts`) automatically targets `https://<local-ip>/api/v1` and `wss://<local-ip>/ws` (zero hardcoded `localhost` calls).

3. **Open `https://<local-ip>/qr/<signed-token>` on iOS Safari or Android Chrome:**
   - Because local dev uses a self-signed TLS 1.3 certificate:
     - **iOS Safari:** tap **Show Details → visit this website** (no app install required).
     - **Android Chrome:** tap **Advanced → Proceed to `<local-ip>` (unsafe)**.
   - The zero-login QR menu opens immediately with `0 px` horizontal overflow; orders submitted from the phone flow directly into KDS (`/kds`) and turn the table Yellow (`awaiting_order`) on Waiter tablets (`/waiter`).

---

## 2. Automated Verification Commands

### Offline Infrastructure & Dynamic Origin Audit (runs in `frontend-build` CI job)
```bash
python scripts/verify_mobile_lan_qr.py --static-only
```

### Live LAN TLS 1.3, CORS & iOS Safari / Android Chrome CDP Audit (runs in `live-stack-smoke` CI job)
```bash
python scripts/verify_mobile_lan_qr.py --live-host auto
# Or specify an explicit LAN IP:
python scripts/verify_mobile_lan_qr.py --live-host 192.168.1.42
```

Or via `pytest`:
```bash
pytest tests/unit/test_mobile_lan_qr_day18.py -v
pytest tests/integration/test_mobile_lan_qr_live.py -v
```
