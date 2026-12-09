# Creem Checkout Bot

Telegram GUI bot: Creem checkout autofill + card fill, with a global proxy pool
(all schemes + Webshare import), all-country support, proxy rotation and a US
region spoof.

Files:

- `bot.py` — bot
- `requirements.txt` — deps
- `Dockerfile`, `railway.json` — Railway deploy
- `.env.example` — env template
- `run_pc.bat` — Windows launcher
- `proxies.json` — saved pool (created at `DATA_DIR`)

---

## Proxy behaviour

`STRICT_GEO=0` is the default, so **every country works**:

- Proxies exiting in `PROXY_COUNTRY` (default `US`) are picked **first**.
- Any other country is still accepted as a fallback — no more
  `No proxy exits in US` failures.
- Every context verifies the real exit IP/country via a browser request
  (`api.country.is` → `ipinfo.io` → `ipapi.co`) and stores it on the proxy.
- `FORCE_US_REGION=1` makes Chromium present as **US** regardless of the proxy
  country: `America/New_York` timezone, `en-US` locale/languages and a US
  geolocation. The storefront/checkout address block shows United States either
  way, because the bot also drives the country selector.
- WebRTC non-proxied UDP is disabled so the local IP doesn't leak.
- If every proxy fails, the bot still opens a direct context (US fingerprint) so
  a checkout never dies from proxy trouble. Set `STRICT_GEO=1` to forbid that.

Old behaviour (reject anything not `PROXY_COUNTRY`) returns only when
`STRICT_GEO=1`.

---

## Proxy rotation

`PROXY_ROTATION` (also toggleable in **Settings → Rotation**):

- `session` (default) — round-robin: every checkout gets the next proxy.
- `on_fail` — stick to one proxy until it fails, then move on.
- `every_n` — rotate after `PROXY_ROTATE_EVERY` uses of a proxy (default 1).
- `off` — always use the first healthy proxy.

Failed proxies are marked dead after 3 failures and skipped automatically.
`Proxy Pool` shows per-proxy use count, country and latency.

---

## PC (Windows)

1. Open this folder in a terminal.
2. Run `run_pc.bat` (creates venv, installs deps + Chromium, starts bot).
   Or manually:

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
set TELEGRAM_BOT_TOKEN=123456:ABC...
python bot.py
```

3. In Telegram: `/start` → **Proxy Pool** → **Webshare** → paste token, or
   **Add / Paste** proxy lines.
4. Press **Geo Check** so each proxy gets its exit country.
5. Press **New Checkout** and send the URL.

On PC the browser is visible unless `HEADLESS=1`.

---

## Railway

1. Push this folder to a GitHub repo.
2. Railway → **New Project → Deploy from GitHub**.
3. Railway detects `Dockerfile` / `railway.json`.
4. Add variables:

```
TELEGRAM_BOT_TOKEN=...
DATA_DIR=/data
HEADLESS=1
USE_PROXY=1
PROXY_COUNTRY=US
STRICT_GEO=0
FORCE_US_REGION=1
PROXY_ROTATION=session
AUTOTEST=1
```

> If your Railway service already has `STRICT_GEO=1`, change it to `0` (or
> delete it). That variable is what produced
> `No proxy exits in US`. Non-US proxies are fine now.

5. **Add a Volume** mounted at `/data` so `proxies.json` survives restarts.
6. Deploy. Logs show `Chromium ready` and `Polling…`.

The `Dockerfile` is based on
`mcr.microsoft.com/playwright/python:v1.48.0-jammy`, so Chromium and all native
libraries are already present. `HEADLESS` auto-defaults to `1` when Railway is
detected.

---

## Proxy formats

```
1.2.3.4:8000
1.2.3.4:8000:user:pass          # Webshare default
user:pass@1.2.3.4:8000
http://1.2.3.4:8000
https://user:pass@1.2.3.4:443
socks4://1.2.3.4:1080
socks5://user:pass@1.2.3.4:1080
```

Upload a `.txt` file with one proxy per line, or paste lines in chat.

## Webshare

Proxy Pool → **Webshare** → send API token. The bot calls:

```
GET https://proxy.webshare.io/api/v2/proxy/list/?mode=direct&page=1&page_size=100
Authorization: Token <token>
```

Token is used once and not stored.

---

## Bot GUI

- 🚀 New Checkout — send checkout URL
- 📊 Status — session, proxy, browser mode
- 🌐 Proxy Pool — add, Webshare, Test All (TCP), Geo Check (browser), remove dead
- ⚙️ Settings — Proxy on/off, headless/visible, autotest, US region spoof,
  rotation mode, strict geo on/off
- ❓ Help

Commands: `/start /help /status /proxy /dump /cancel`

---

## Notes

- `Test All` is a fast TCP reachability check.
- `Geo Check` launches a browser per proxy (slower) and records country/IP/timezone.
- With `STRICT_GEO=0` (default) any country is usable; preferred-country exits
  are picked first. With `STRICT_GEO=1`, zero matching exits = checkout refused.
- `FORCE_US_REGION=1` sets US timezone/locale/geolocation even on non-US proxies.
- `proxies.json` contains credentials in plain text. Keep the repo private and
  the Railway volume private.
