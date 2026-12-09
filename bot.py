#!/usr/bin/env python3
"""
Telegram Creem Checkout Assistant — US-Only Auto Fill + Card
Single file. Isolated sessions. Card wiped after use.

Fill pipeline is verify-retry: every field is read back after typing.
Custom (non-native) dropdowns are driven by role=listbox/option then text.
Card expiry is typed as digits (MMYY) so masked inputs auto-insert the slash,
which is what breaks naive "MM/YY" typing.
"""

import asyncio
import html
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
import traceback
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import Dict, Optional, List, Tuple
from urllib.parse import urlparse

try:
    from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.ext import (
        Application, CommandHandler, MessageHandler, CallbackQueryHandler,
        ContextTypes, filters,
    )
except ImportError:
    print("ERROR: pip install python-telegram-bot[job-queue]==21.6")
    sys.exit(1)

try:
    from playwright.async_api import async_playwright, Browser, BrowserContext, Page, ElementHandle
    from playwright.async_api import TimeoutError as PlaywrightTimeout
    from playwright.async_api import Error as PlaywrightError
except ImportError:
    print("ERROR: pip install playwright==1.48.0 && playwright install chromium")
    sys.exit(1)

try:
    from faker import Faker
except ImportError:
    print("ERROR: pip install faker")
    sys.exit(1)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "9215063925:AAFeIJ4bqWnOWAAD4Xw6pqm7cAC-XKrWsww").strip()
SESSION_TIMEOUT_MINUTES = 30
MAX_CONCURRENT_SESSIONS = 40

fake = Faker("en_US")

WAITING_URL, WAITING_CARD, ON_DONE = range(3)

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("creem_bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Global config + proxy pool
# ---------------------------------------------------------------------------

DATA_DIR = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    pass

IS_CLOUD = bool(
    os.environ.get("RAILWAY_ENVIRONMENT")
    or os.environ.get("RAILWAY_PROJECT_ID")
    or os.environ.get("FLY_APP_NAME")
)


def _env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, default)).strip())
    except Exception:
        return default


CONFIG = {
    "use_proxy": _env_bool("USE_PROXY", True),
    "headless": _env_bool("HEADLESS", IS_CLOUD),
    "autotest": _env_bool("AUTOTEST", True),
    # ALL-COUNTRY proxies are accepted. This is only a PREFERENCE: proxies
    # exiting in this country are picked first, any other country is a valid
    # fallback. It is never a hard requirement anymore.
    "prefer_country": (os.environ.get("PROXY_COUNTRY", "US") or "").strip().upper(),
    # Kept for backwards compat: STRICT_GEO=1 restores the old reject behaviour.
    "strict_geo": _env_bool("STRICT_GEO", False),
    # Present the browser as US no matter which country the proxy exits from
    # (timezone + locale + language + geolocation). This is what makes the
    # storefront/checkout show United States even on a non-US proxy.
    "force_us_region": _env_bool("FORCE_US_REGION", True),
    # Proxy rotation: off | session | on_fail | every_n
    "rotation": (os.environ.get("PROXY_ROTATION", "session") or "").strip().lower(),
    "rotate_every": max(1, _env_int("PROXY_ROTATE_EVERY", 1)),
    # When proxies are configured, never silently fall back to a direct IP.
    "require_proxy": _env_bool("REQUIRE_PROXY", True),
}

PROXY_SCHEMES = ("http", "https", "socks4", "socks5")


@dataclass
class Proxy:
    host: str
    port: int
    scheme: str = "http"
    username: Optional[str] = None
    password: Optional[str] = None
    source: str = "manual"
    ok: bool = True
    latency_ms: Optional[int] = None
    fails: int = 0
    checked_at: Optional[str] = None
    ip: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    timezone: Optional[str] = None
    uses: int = 0
    error: Optional[str] = None

    @property
    def server(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def key(self) -> str:
        cred = f"{self.username}:{self.password}@" if self.username else ""
        return f"{self.scheme}://{cred}{self.host}:{self.port}"

    def playwright(self) -> dict:
        d = {"server": self.server}
        if self.username:
            d["username"] = self.username
            d["password"] = self.password or ""
        return d

    def display(self, mask: bool = True) -> str:
        auth = ""
        if self.username:
            auth = f"{self.username}:{'***' if mask else (self.password or '')}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    def geo_label(self) -> str:
        bits = []
        if self.country:
            bits.append(self.country.upper())
        if self.ip:
            bits.append(self.ip)
        return " ".join(bits)

    def to_dict(self) -> dict:
        return {
            "host": self.host, "port": self.port, "scheme": self.scheme,
            "username": self.username, "password": self.password,
            "source": self.source,
            "ip": self.ip, "country": self.country,
            "city": self.city, "timezone": self.timezone,
            "uses": self.uses, "error": self.error,
        }

    @staticmethod
    def from_dict(d: dict) -> "Proxy":
        return Proxy(
            host=d.get("host", ""), port=int(d.get("port", 0)),
            scheme=d.get("scheme", "http"),
            username=d.get("username") or None,
            password=d.get("password") or None,
            source=d.get("source", "saved"),
            ip=d.get("ip"), country=d.get("country"),
            city=d.get("city"), timezone=d.get("timezone"),
            uses=int(d.get("uses", 0) or 0), error=d.get("error"),
        )


def parse_proxy_line(line: str) -> Optional[Proxy]:
    """Accepts:
        host:port
        host:port:user:pass            (Webshare default)
        user:pass@host:port
        scheme://host:port
        scheme://user:pass@host:port
        socks5://host:port:user:pass
    """
    raw = (line or "").strip()
    if not raw or raw.startswith("#"):
        return None
    scheme = "http"
    m = re.match(r"^([A-Za-z0-9]+)://", raw)
    if m:
        s = m.group(1).lower()
        if s in ("socks4a",):
            s = "socks4"
        if s in ("socks5h",):
            s = "socks5"
        if s in PROXY_SCHEMES:
            scheme = s
            raw = raw[m.end():]
        else:
            return None

    user: Optional[str] = None
    pw: Optional[str] = None
    if "@" in raw:
        creds, raw = raw.rsplit("@", 1)
        if ":" in creds:
            user, pw = creds.split(":", 1)
        else:
            user = creds

    parts = raw.split(":")
    if len(parts) == 2:
        host, port_s = parts
    elif len(parts) >= 4:
        host, port_s, user, pw = parts[0], parts[1], parts[2], ":".join(parts[3:])
    elif len(parts) == 3:
        host, port_s, user = parts
    else:
        return None

    try:
        port = int(port_s)
    except Exception:
        return None
    if not host or not (0 < port < 65536):
        return None
    return Proxy(host=host.strip(), port=port, scheme=scheme,
                 username=(user or None), password=(pw if pw is not None else None))


async def tcp_check(host: str, port: int, timeout: float = 6.0) -> Tuple[bool, Optional[int]]:
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        return True, int((time.perf_counter() - t0) * 1000)
    except Exception:
        return False, None


class ProxyPool:
    def __init__(self):
        self.proxies: List[Proxy] = []
        self._rr = 0
        self._current: Optional[Proxy] = None
        self._lock = asyncio.Lock()
        self.last_error: Optional[str] = None
        self.path = os.path.join(DATA_DIR, "proxies.json")

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for d in data:
                p = Proxy.from_dict(d)
                if p.host and p.port:
                    self.proxies.append(p)
            logger.info("Loaded %d proxies from %s", len(self.proxies), self.path)
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning("proxy load failed: %s", e)
        # Optional: supply proxies via env (handy on Railway without a volume).
        raw_env = os.environ.get("PROXIES") or ""
        if raw_env.strip():
            added = 0
            for line in re.split(r"[\r\n,;]+", raw_env):
                if line.strip() and self.add_line(line.strip()):
                    added += 1
            if added:
                logger.info("Imported %d proxies from PROXIES env", added)
                self.save()

    def save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump([p.to_dict() for p in self.proxies], f, indent=2)
        except Exception as e:
            logger.warning("proxy save failed: %s", e)

    def add_line(self, line: str) -> Optional[Proxy]:
        p = parse_proxy_line(line)
        if p is None:
            return None
        if any(x.key == p.key for x in self.proxies):
            return None
        self.proxies.append(p)
        return p

    def add_text(self, text: str) -> Tuple[int, int]:
        added = skipped = 0
        for line in re.split(r"[\r\n]+", text or ""):
            if not line.strip():
                continue
            if self.add_line(line):
                added += 1
            else:
                skipped += 1
        if added:
            self.save()
        return added, skipped

    def healthy(self) -> List[Proxy]:
        return [p for p in self.proxies if p.ok]

    def remove_dead(self) -> int:
        before = len(self.proxies)
        self.proxies = [p for p in self.proxies if p.ok]
        n = before - len(self.proxies)
        if n:
            self.save()
        return n

    def clear(self) -> int:
        n = len(self.proxies)
        self.proxies = []
        self.save()
        return n

    def mark_ok(self, p: Proxy, ms: Optional[int] = None):
        p.ok = True
        p.fails = 0
        p.error = None
        if ms is not None:
            p.latency_ms = ms
        self.last_error = None
        p.checked_at = datetime.utcnow().strftime("%H:%M:%S")

    def mark_fail(self, p: Proxy, error: Optional[str] = None):
        p.fails += 1
        if error:
            p.error = error[:200]
            self.last_error = f"{p.display()}: {p.error}"
        if p.fails >= 3:
            p.ok = False
        if self._current is p and not p.ok:
            self._current = None
        p.checked_at = datetime.utcnow().strftime("%H:%M:%S")
        self.save()

    def mark_dead(self, p: Proxy, error: Optional[str] = None):
        """Immediate hard fail for tunnel/auth errors — never reuse this proxy."""
        p.fails = max(p.fails + 1, 3)
        p.ok = False
        if error:
            p.error = error[:200]
        self.last_error = f"{p.display()}: {p.error or 'unreachable'}"
        if self._current is p:
            self._current = None
        p.checked_at = datetime.utcnow().strftime("%H:%M:%S")
        logger.warning("proxy marked dead: %s (%s)", p.display(), p.error or "")
        self.save()

    async def acquire(self) -> Optional[Proxy]:
        async with self._lock:
            pool = self.healthy()
            if not pool:
                return None
            mode = (CONFIG.get("rotation") or "session").strip().lower()
            ordered = self._ordered(pool)

            if mode == "off":
                p = ordered[0]
                p.uses += 1
                return p

            if mode == "every_n":
                limit = max(1, int(CONFIG.get("rotate_every", 1) or 1))
                available = [p for p in ordered if p.uses < limit]
                if not available:
                    for p in ordered:
                        p.uses = 0
                    available = ordered
                p = available[0]
                p.uses += 1
                self.save()
                return p

            if mode == "on_fail":
                cur = self._current
                if cur is None or cur not in pool or not cur.ok:
                    self._current = ordered[0]
                p = self._current
                p.uses += 1
                return p

            # session (default): rotate every checkout, preferred country first
            self._rr %= len(ordered)
            p = ordered[self._rr]
            self._rr = (self._rr + 1) % len(ordered)
            p.uses += 1
            return p

    def _ordered(self, pool: List[Proxy]) -> List[Proxy]:
        """Preferred-country proxies first, then by latency; everything is usable."""
        prefer = (CONFIG.get("prefer_country") or "").strip().upper()

        def rank(p: Proxy):
            pref = 0 if (prefer and (p.country or "").upper() == prefer) else 1
            lat = p.latency_ms if p.latency_ms is not None else 999999
            return (pref, lat)

        return sorted(pool, key=rank)

    async def test_all(self, concurrency: int = 20) -> dict:
        if not self.proxies:
            return {"total": 0, "ok": 0}
        sem = asyncio.Semaphore(concurrency)

        async def one(p: Proxy):
            async with sem:
                ok, ms = await tcp_check(p.host, p.port)
                p.ok = ok
                p.latency_ms = ms
                p.fails = 0 if ok else max(p.fails, 3)
                p.checked_at = datetime.utcnow().strftime("%H:%M:%S")

        await asyncio.gather(*(one(p) for p in self.proxies))
        self.save()
        return {"total": len(self.proxies), "ok": len(self.healthy())}

    async def test_geo(self, concurrency: int = 4) -> dict:
        if not self.proxies:
            return {"total": 0, "ok": 0, "matched": 0}
        sem = asyncio.Semaphore(concurrency)

        async def one(p: Proxy):
            async with sem:
                await check_proxy_geo(p)

        await asyncio.gather(*(one(p) for p in self.proxies))
        self.save()
        prefer = CONFIG.get("prefer_country")
        matched = len([p for p in self.proxies if p.ok and (not prefer or (p.country or "").upper() == prefer)])
        return {"total": len(self.proxies), "ok": len(self.healthy()), "matched": matched}


proxy_pool = ProxyPool()


def _webshare_sync(api_key: str, page_size: int = 100) -> List[Proxy]:
    base = (
        "https://proxy.webshare.io/api/v2/proxy/list/"
        f"?mode=direct&page=1&page_size={page_size}"
    )
    urls = []
    # All-country import by default. Set WEBSHARE_COUNTRY=US only if you want to
    # restrict the Webshare download to one country.
    country = (os.environ.get("WEBSHARE_COUNTRY") or "").strip().upper()
    if country:
        # Webshare v2 supports country_code__in; fall back if the plan rejects it.
        urls.append(base + f"&country_code__in={country}")
    urls.append(base)

    data = None
    last_err: Optional[Exception] = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Token {api_key}"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.loads(r.read().decode("utf-8", "ignore"))
            break
        except Exception as e:
            last_err = e
            continue
    if data is None:
        raise last_err or RuntimeError("webshare request failed")

    out: List[Proxy] = []
    for it in data.get("results", []):
        host = it.get("proxy_address")
        port = it.get("port")
        if not host or not port:
            continue
        valid = it.get("valid")
        out.append(Proxy(
            host=host, port=int(port), scheme="http",
            username=it.get("username") or None,
            password=it.get("password") or None,
            source="webshare",
            ok=True if valid is None else bool(valid),
            country=(it.get("country_code") or it.get("country") or None),
            city=it.get("city_name") or it.get("city") or None,
            error=None if (valid is None or valid) else "webshare marked invalid",
        ))
    return out


async def webshare_fetch(api_key: str) -> List[Proxy]:
    return await asyncio.to_thread(_webshare_sync, api_key)


NON_DIGITS = re.compile(r"\D+")


def digits(s: str) -> str:
    return NON_DIGITS.sub("", s or "")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).lower()


class Stage(Enum):
    IDLE = auto()
    OPENING = auto()
    FILLING = auto()
    PAYMENT = auto()
    DONE = auto()
    ERROR = auto()


FIRST_NAMES = [
    "James", "John", "Robert", "Michael", "William", "David", "Richard",
    "Mary", "Patricia", "Jennifer", "Linda", "Elizabeth", "Susan", "Jessica",
    "Alex", "Chris", "Jordan", "Taylor", "Morgan", "Casey", "Ryan", "Nathan",
]
LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Anderson", "Taylor", "Thomas", "Moore", "Jackson",
    "Martin", "Lee", "White", "Harris", "Clark", "Lewis", "Walker", "Hall",
]


def random_cardholder() -> str:
    return f"{random.choice(FIRST_NAMES)} {random.choice(LAST_NAMES)}"


# Real US states for dropdown matching
US_STATES = [
    ("AL", "Alabama"), ("AK", "Alaska"), ("AZ", "Arizona"), ("AR", "Arkansas"),
    ("CA", "California"), ("CO", "Colorado"), ("CT", "Connecticut"), ("DE", "Delaware"),
    ("FL", "Florida"), ("GA", "Georgia"), ("HI", "Hawaii"), ("ID", "Idaho"),
    ("IL", "Illinois"), ("IN", "Indiana"), ("IA", "Iowa"), ("KS", "Kansas"),
    ("KY", "Kentucky"), ("LA", "Louisiana"), ("ME", "Maine"), ("MD", "Maryland"),
    ("MA", "Massachusetts"), ("MI", "Michigan"), ("MN", "Minnesota"), ("MS", "Mississippi"),
    ("MO", "Missouri"), ("MT", "Montana"), ("NE", "Nebraska"), ("NV", "Nevada"),
    ("NH", "New Hampshire"), ("NJ", "New Jersey"), ("NM", "New Mexico"), ("NY", "New York"),
    ("NC", "North Carolina"), ("ND", "North Dakota"), ("OH", "Ohio"), ("OK", "Oklahoma"),
    ("OR", "Oregon"), ("PA", "Pennsylvania"), ("RI", "Rhode Island"), ("SC", "South Carolina"),
    ("SD", "South Dakota"), ("TN", "Tennessee"), ("TX", "Texas"), ("UT", "Utah"),
    ("VT", "Vermont"), ("VA", "Virginia"), ("WA", "Washington"), ("WV", "West Virginia"),
    ("WI", "Wisconsin"), ("WY", "Wyoming"), ("DC", "District of Columbia"),
]


def generate_us_identity() -> dict:
    abbr, full = random.choice(US_STATES)
    street = fake.street_address()
    # split apt/suite out of the street line — we merge it back cleanly below
    street = re.sub(r"\s+(Apt\.?|Suite|Ste\.?)\s*[\w-]+", "", street, flags=re.I).strip()
    city = fake.city()
    try:
        zip_code = fake.zipcode_in_state(abbr)
    except Exception:
        zip_code = fake.zipcode()
    if not zip_code:
        zip_code = fake.zipcode()
    apt = ""
    if random.random() > 0.6:
        apt = fake.secondary_address()
    return {
        "email": fake.free_email(),
        "full_name": fake.name(),
        "street": street,
        "apartment": apt,
        "state": abbr,          # CA
        "state_full": full,     # California
        "city": city,
        "zip": zip_code,
    }


@dataclass
class UserSession:
    user_id: int
    chat_id: int
    stage: Stage = Stage.IDLE
    url: Optional[str] = None
    context: Optional[BrowserContext] = None
    page: Optional[Page] = None
    identity: Optional[dict] = None
    card_number: Optional[str] = None
    card_exp: Optional[str] = None
    card_cvv: Optional[str] = None
    cardholder: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.utcnow)
    last_activity: datetime = field(default_factory=datetime.utcnow)
    temp_dir: Optional[str] = None
    proxy: Optional[Proxy] = None

    def touch(self):
        self.last_activity = datetime.utcnow()

    def is_expired(self) -> bool:
        return datetime.utcnow() - self.last_activity > timedelta(minutes=SESSION_TIMEOUT_MINUTES)

    def wipe_card(self):
        self.card_number = None
        self.card_exp = None
        self.card_cvv = None
        self.cardholder = None


sessions: Dict[int, UserSession] = {}
playwright_instance = None
main_browser: Optional[Browser] = None
session_lock = asyncio.Lock()


# ---------------------------------------------------------------------------
# Selector banks
# ---------------------------------------------------------------------------

COUNTRY_SELECT_SELECTORS = [
    'select[name*="country" i]',
    'select[id*="country" i]',
    'select[name="country"]',
    'select[name="billingCountry"]',
    'select[autocomplete="country"]',
    'select[autocomplete="country-name"]',
]

CARD_NUMBER_SELECTORS = [
    'input[autocomplete="cc-number"]',
    'input[name*="cardnumber" i]',
    'input[name*="card-number" i]',
    'input[name*="card_number" i]',
    'input[name="number"]',
    'input[placeholder*="1234"]',
    'input[placeholder*="Card number" i]',
    'input[aria-label*="Card number" i]',
    'input[id*="cardNumber" i]',
    'input[id*="card-number" i]',
    'input[data-elements-stable-field-name="cardNumber"]',
    'input[inputmode="numeric"][maxlength="19"]',
    'input[inputmode="numeric"][maxlength="16"]',
    'input[maxlength="19"]',
    'input[maxlength="16"]',
]

CARD_EXP_SELECTORS = [
    'input[autocomplete="cc-exp"]',
    'input[name*="expir" i]',
    'input[name*="exp-date" i]',
    'input[name*="exp_date" i]',
    'input[name="expiry"]',
    'input[id*="expir" i]',
    'input[id*="cardExpiry" i]',
    'input[placeholder*="MM / YY" i]',
    'input[placeholder*="MM/YY" i]',
    'input[placeholder*="MM / YYYY" i]',
    'input[placeholder*="MM/YYYY" i]',
    'input[placeholder*="/" i]',
    'input[aria-label*="expir" i]',
    'input[data-elements-stable-field-name="cardExpiry"]',
    'input[maxlength="5"]',
]

CARD_MM_SELECTORS = [
    'input[name*="exp-month" i]',
    'input[name*="expMonth" i]',
    'input[placeholder="MM"]',
    'input[aria-label*="month" i]',
]

CARD_YY_SELECTORS = [
    'input[name*="exp-year" i]',
    'input[name*="expYear" i]',
    'input[placeholder="YY"]',
    'input[placeholder="YYYY"]',
    'input[aria-label*="year" i]',
]

CARD_CVV_SELECTORS = [
    'input[autocomplete="cc-csc"]',
    'input[name*="cvc" i]',
    'input[name*="cvv" i]',
    'input[name*="security" i]',
    'input[placeholder*="CVV" i]',
    'input[placeholder*="CVC" i]',
    'input[placeholder*="Security" i]',
    'input[aria-label*="CVV" i]',
    'input[aria-label*="CVC" i]',
    'input[aria-label*="security" i]',
    'input[id*="cvc" i]',
    'input[id*="cvv" i]',
    'input[data-elements-stable-field-name="cardCvc"]',
    'input[maxlength="4"]',
    'input[maxlength="3"]',
]

CARD_NAME_SELECTORS = [
    'input[autocomplete="cc-name"]',
    'input[name*="holder" i]',
    'input[name*="cardname" i]',
    'input[name*="card-name" i]',
    'input[placeholder*="Cardholder" i]',
    'input[placeholder*="Name on card" i]',
    'input[placeholder*="Name on the card" i]',
    'input[aria-label*="Cardholder" i]',
    'input[aria-label*="Name on card" i]',
    'input[id*="cardholder" i]',
    'input[name="cardholderName"]',
]


# ---------------------------------------------------------------------------
# Low-level DOM helpers (frame-aware)
# ---------------------------------------------------------------------------

def _roots(page: Page) -> List:
    """Main frame first, then every child frame (Stripe/Creem card iframes)."""
    roots = [page]
    try:
        for fr in page.frames:
            if fr != page.main_frame:
                roots.append(fr)
    except Exception:
        pass
    return roots


async def _visible(el: ElementHandle) -> bool:
    try:
        return await el.is_visible()
    except Exception:
        return False


async def find_all(page: Page, selectors: List[str]) -> List[Tuple[ElementHandle, object, str]]:
    found: List[Tuple[ElementHandle, object, str]] = []
    for root in _roots(page):
        for sel in selectors:
            try:
                els = await root.query_selector_all(sel)
            except Exception:
                continue
            for el in els:
                if await _visible(el):
                    found.append((el, root, sel))
    return found


async def find_first(page: Page, selectors: List[str]) -> Tuple[Optional[ElementHandle], object]:
    for root in _roots(page):
        for sel in selectors:
            try:
                els = await root.query_selector_all(sel)
            except Exception:
                continue
            for el in els:
                if await _visible(el):
                    return el, root
    return None, None


async def wait_for_any(page: Page, selectors: List[str], timeout_ms: int = 8000,
                       interval: float = 0.25) -> Optional[ElementHandle]:
    attempts = max(1, int(timeout_ms / 1000 / interval))
    for _ in range(attempts):
        el, _root = await find_first(page, selectors)
        if el:
            return el
        await asyncio.sleep(interval)
    return None


INPUT_SKIP_TYPES = {"hidden", "checkbox", "radio", "submit", "button",
                    "search", "file", "image", "reset", "date", "time"}

CARD_META_WORDS = ("card", "cvc", "cvv", "expir", "security code",
                   "name on card", "cardholder")
NON_BILLING_WORDS = ("search", "coupon", "promo", "discount", "phone", "company",
                     "vat", "tax id", "gift", "email me", "subscribe", "password")


async def collect_inputs(root, include_disabled: bool = False) -> List[dict]:
    """Every visible, editable text input inside a root, sorted by visual position."""
    out: List[dict] = []
    try:
        els = await root.query_selector_all("input")
    except Exception:
        return out
    for el in els:
        try:
            if not await el.is_visible():
                continue
            typ = (await el.get_attribute("type") or "text").lower()
            if typ in INPUT_SKIP_TYPES:
                continue
            if await el.get_attribute("readonly") is not None:
                continue
            disabled = await el.get_attribute("disabled") is not None
            if disabled and not include_disabled:
                continue
            box = await el.bounding_box()
            if not box or box["width"] < 20 or box["height"] < 8:
                continue
            val = await el.input_value()
            meta = " ".join([
                (await el.get_attribute("placeholder") or ""),
                (await el.get_attribute("aria-label") or ""),
                (await el.get_attribute("name") or ""),
                (await el.get_attribute("id") or ""),
                (await el.get_attribute("autocomplete") or ""),
            ]).lower()
            out.append({"el": el, "box": box, "value": val or "", "type": typ,
                        "meta": meta, "disabled": disabled})
        except Exception:
            continue
    out.sort(key=lambda d: (round(d["box"]["y"] / 8), d["box"]["x"]))
    return out


def group_rows(items: List[dict], tol: float = 12.0) -> List[List[dict]]:
    rows: List[List[dict]] = []
    for it in items:
        for row in rows:
            if abs(row[0]["box"]["y"] - it["box"]["y"]) <= tol:
                row.append(it)
                break
        else:
            rows.append([it])
    for row in rows:
        row.sort(key=lambda i: i["box"]["x"])
    rows.sort(key=lambda r: min(i["box"]["y"] for i in r))
    return rows


async def pick_form_root(page: Page):
    """The frame/page containing the most empty text inputs is the active form."""
    best, best_score = page, -1
    for root in _roots(page):
        items = await collect_inputs(root)
        score = sum(1 for i in items if not i["value"])
        if score > best_score:
            best, best_score = root, score
    return best


async def inventory_text(page: Page, limit: int = 30) -> str:
    """Compact field map used by /dump and the auto retry report."""
    lines: List[str] = []
    for root in _roots(page):
        try:
            items = await collect_inputs(root, include_disabled=True)
        except Exception:
            items = []
        if not items:
            continue
        lines.append("[main]" if root == page else "[frame]")
        for it in items[:limit]:
            b = it["box"]
            flag = " DISABLED" if it.get("disabled") else ""
            lines.append(
                f" {int(b['x'])},{int(b['y'])} {it['type']}{flag} "
                f"meta='{it['meta'][:50]}' val='{it['value'][:16]}'"
            )
        if len(lines) > 50:
            break
    try:
        combos = page.locator('[role="combobox"], button')
        n = await combos.count()
        picked = []
        for k in range(min(n, 40)):
            el = combos.nth(k)
            try:
                if not await el.is_visible():
                    continue
                t = norm(await el.inner_text())
                if t and len(t) < 40 and any(
                    w in t for w in ("state", "country", "united", "select", "province")
                ):
                    picked.append(t)
            except Exception:
                continue
        if picked:
            lines.append("[selects] " + " | ".join(picked[:8]))
    except Exception:
        pass
    return "\n".join(lines) if lines else "No visible inputs found."


async def fill_value(el: ElementHandle, value: str, delay: int = 30) -> bool:
    """Click, clear, type. Returns False only when the element refuses all input."""
    try:
        await el.scroll_into_view_if_needed(timeout=1500)
    except Exception:
        pass
    try:
        await el.click(timeout=3000)
    except Exception:
        try:
            await el.click(timeout=3000, force=True)
        except Exception:
            return False
    try:
        await el.fill("")
    except Exception:
        try:
            await el.press("Control+A")
            await el.press("Backspace")
        except Exception:
            pass
    try:
        await el.type(value, delay=delay)
    except Exception:
        try:
            await el.fill(value)
        except Exception:
            return False
    return True


async def read_value(el: ElementHandle) -> Optional[str]:
    try:
        return await el.input_value()
    except Exception:
        return None


async def verify_value(el: ElementHandle, expected: str, *, numeric: bool = False,
                       min_len: Optional[int] = None) -> bool:
    got = await read_value(el)
    if got is None:
        return True  # unreadable iframe field — trust the type call
    if numeric:
        g = digits(got)
        e = digits(expected)
        if min_len is not None:
            return len(g) >= min_len
        return bool(g) and (g == e or g.endswith(e) or e.startswith(g))
    return norm(expected) and (norm(expected) in norm(got) or norm(got) == norm(expected))


async def fill_verified(page: Page, selectors: List[str], value: str, *, name: str = "field",
                        numeric: bool = False, min_len: Optional[int] = None,
                        delay: int = 30) -> bool:
    """Locate the first visible field matching selectors, type, read back, retry once."""
    if value is None or value == "":
        return False
    el, _ = await find_first(page, selectors)
    if el is None:
        logger.debug("fill %s: input not found", name)
        return False

    if await fill_value(el, value, delay=delay) and await verify_value(
        el, value, numeric=numeric, min_len=min_len
    ):
        return True

    # retry harder: select-all, backspace, slower typing
    try:
        await el.click(timeout=2000)
        try:
            await el.press("Control+A")
            await el.press("Backspace")
        except Exception:
            pass
        await el.type(value, delay=max(delay, 45))
        if await verify_value(el, value, numeric=numeric, min_len=min_len):
            return True
    except Exception:
        pass
    logger.debug("fill %s: verification failed", name)
    return False


async def pick_option(page: Page, texts: List[str]) -> bool:
    """Click an option in an open listbox. Tries role=option, then exact text."""
    for text in texts:
        try:
            loc = page.get_by_role("option", name=re.compile(rf"^{re.escape(text)}$", re.I))
            n = await loc.count()
            for k in range(min(n, 3)):
                try:
                    await loc.nth(k).click(timeout=2500)
                    await asyncio.sleep(0.35)
                    return True
                except Exception:
                    continue
        except Exception:
            pass
    for text in texts:
        try:
            loc = page.get_by_text(text, exact=True)
            n = await loc.count()
            for k in range(n - 1, max(-1, n - 4), -1):
                try:
                    await loc.nth(k).click(timeout=2500)
                    await asyncio.sleep(0.35)
                    return True
                except Exception:
                    continue
        except Exception:
            pass
    return False


async def dismiss_overlays(page: Page):
    """Kill cookie banners / stray popovers that swallow clicks."""
    for label in ["Accept", "Accept all", "Accept All", "I agree", "Got it", "Close"]:
        try:
            loc = page.get_by_role("button", name=re.compile(rf"^{re.escape(label)}$", re.I))
            if await loc.count() and await loc.first.is_visible():
                await loc.first.click(timeout=1500)
                await asyncio.sleep(0.3)
        except Exception:
            pass
    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Checkout URL sanity
# ---------------------------------------------------------------------------

def is_valid_creem_url(url: str) -> bool:
    url = (url or "").strip()
    if not url.lower().startswith("http"):
        return False
    if "creem" not in url.lower():
        return False
    try:
        return bool(urlparse(url).netloc)
    except Exception:
        return False


def parse_card_message(text: str) -> Optional[dict]:
    """Accept: '4111... MM/YY CVV', '4111 1111 1111 1111 11/28 123',
    '4111...|MM/YY|CVV', '4111... MM YY CVV'."""
    text = (text or "").strip()
    if not text:
        return None

    # pipe format: number|MM/YY|CVV  or  number|MM|YYYY|CVV
    if "|" in text:
        parts = [p.strip() for p in text.split("|") if p.strip()]
        if len(parts) >= 3:
            num = digits(parts[0])
            if len(parts) >= 4:
                exp_raw = f"{digits(parts[1])}/{digits(parts[2])}"
                cvv = digits(parts[3])
            else:
                exp_raw = parts[1].replace(" ", "")
                cvv = digits(parts[2])
            if len(num) >= 13 and 3 <= len(cvv) <= 4 and normalize_exp(exp_raw):
                return {"number": num, "exp": exp_raw, "cvv": cvv}

    tokens = [t for t in re.split(r"[\s,;]+", text) if t]
    if not tokens:
        return None

    # --- card number: leading digit tokens until we have >= 13 digits ---
    number = ""
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if re.fullmatch(r"\d+", t) and len(number) < 13:
            number += t
            i += 1
            continue
        break
    if not (13 <= len(number) <= 19):
        # last chance: a single contiguous run anywhere
        m = re.search(r"\d{13,19}", text)
        if m:
            number = m.group(0)
            i = 1
        else:
            return None

    rest = " ".join(tokens[i:])

    # --- expiry ---
    exp = None
    m = re.search(r"\b(\d{1,2})\s*[/\-]\s*(\d{2,4})\b", rest)
    if m:
        mm = int(m.group(1))
        yy = m.group(2)
        if 1 <= mm <= 12:
            exp = f"{mm:02d}/{yy[-2:]}"
        rest = rest.replace(m.group(0), " ")

    # --- cvv ---
    cvv = None
    for t in re.findall(r"\b\d{3,4}\b", rest):
        cvv = t
    if not cvv:
        # cvv may sit in the same token stream as the type
        tail = digits(rest)
        if 3 <= len(tail) <= 4:
            cvv = tail

    # --- 'MM YY CVV' fallback when no slash was used ---
    if not exp:
        m2 = re.search(r"\b(\d{1,2})\s+(\d{2,4})\b", rest)
        if m2 and 1 <= int(m2.group(1)) <= 12:
            exp = f"{int(m2.group(1)):02d}/{m2.group(2)[-2:]}"

    if number and exp and cvv:
        return {"number": number, "exp": exp, "cvv": cvv}
    return None


def normalize_exp(exp: str) -> Optional[Tuple[str, str]]:
    """Return (MM, YY) from any common expiry representation."""
    e = (exp or "").strip().replace(" ", "").replace("-", "/")
    if not e:
        return None
    if re.fullmatch(r"\d{4}", e):          # MMYY
        mm, yy = e[:2], e[2:]
    elif re.fullmatch(r"\d{6}", e):        # MMYYYY
        mm, yy = e[:2], e[2:]
    elif "/" in e:
        parts = e.split("/")
        if len(parts) != 2:
            return None
        mm, yy = parts
    else:
        return None
    try:
        m = int(mm)
    except Exception:
        return None
    if not 1 <= m <= 12 or len(yy) < 2:
        return None
    return f"{m:02d}", yy[-2:]


# ---------------------------------------------------------------------------
# Session lifecycle
# ---------------------------------------------------------------------------

async def close_session(user_id: int):
    async with session_lock:
        sess = sessions.pop(user_id, None)
    if not sess:
        return
    try:
        sess.wipe_card()
        if sess.page:
            try:
                await sess.page.close()
            except Exception:
                pass
        if sess.context:
            try:
                await sess.context.close()
            except Exception:
                pass
        if sess.temp_dir and os.path.isdir(sess.temp_dir):
            import shutil
            shutil.rmtree(sess.temp_dir, ignore_errors=True)
    except Exception:
        pass


async def get_or_create_session(user_id: int, chat_id: int) -> UserSession:
    async with session_lock:
        if user_id in sessions and not sessions[user_id].is_expired():
            sessions[user_id].touch()
            return sessions[user_id]
        expired = [uid for uid, s in sessions.items() if s.is_expired()]
        for uid in expired:
            await close_session(uid)
        if len(sessions) >= MAX_CONCURRENT_SESSIONS:
            oldest = min(sessions.values(), key=lambda s: s.last_activity)
            await close_session(oldest.user_id)
        sess = UserSession(user_id=user_id, chat_id=chat_id)
        sessions[user_id] = sess
        return sess


async def ensure_browser() -> Browser:
    global playwright_instance, main_browser
    if main_browser is not None:
        try:
            if main_browser.is_connected():
                return main_browser
        except Exception:
            main_browser = None
    if playwright_instance is None:
        playwright_instance = await async_playwright().start()
    main_browser = await playwright_instance.chromium.launch(
        headless=CONFIG["headless"],
        slow_mo=60 if not CONFIG["headless"] else 0,
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-blink-features=AutomationControlled",
            "--start-maximized",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--webrtc-ip-handling-policy=disable_non_proxied_udp",
        ],
    )
    return main_browser


GEO_PAGE_ENDPOINTS = (
    "https://api.country.is/",
    "https://ipinfo.io/json",
    "https://ipapi.co/json/",
    "https://api.myip.com",
    "https://ipwho.is/",
)


def _country_for_ip_sync(ip: str) -> Optional[dict]:
    """Resolve an IP to country using services that don't need the proxy."""
    for url, code_key in (
        (f"http://ip-api.com/json/{ip}?fields=status,countryCode,city,timezone", "countryCode"),
        (f"https://ipwho.is/{ip}", "country_code"),
    ):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r:
                d = json.loads(r.read().decode("utf-8", "ignore"))
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        if d.get("status") not in (None, "success") or d.get("success") is False:
            continue
        country = d.get(code_key) or d.get("country")
        if country:
            return {
                "country": str(country)[:2].upper(),
                "ip": ip,
                "city": d.get("city"),
                "timezone": d.get("timezone"),
            }
    return None


async def _request_geo(context: BrowserContext, timeout: int = 15000) -> Optional[dict]:
    """Fallback geo check via the context's APIRequestContext (also proxied)."""
    for url in (
        "https://api.ipify.org?format=json",
        "https://ipinfo.io/json",
        "https://api.myip.com",
    ):
        try:
            resp = await context.request.get(url, timeout=timeout)
            if not resp.ok:
                continue
            data = json.loads(await resp.text())
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        ip = data.get("ip") or data.get("ip_addr")
        country = data.get("country")
        if country:
            return {
                "country": str(country)[:2].upper(),
                "ip": ip,
                "city": data.get("city"),
                "timezone": data.get("timezone"),
            }
        if ip:
            resolved = await asyncio.to_thread(_country_for_ip_sync, ip)
            if resolved:
                return resolved
    # Last resort: prove the tunnel works for the actual target even if all geo
    # services are blocked. Country stays unknown, but the proxy is usable.
    try:
        resp = await context.request.get("https://www.creem.io", timeout=timeout)
        if resp.ok:
            return {"country": None, "ip": None, "city": None, "timezone": None}
    except Exception:
        pass
    return None


async def context_geo(context: BrowserContext, timeout: int = 15000) -> Optional[dict]:
    """Find the real exit IP/country. Page probes first, then request API."""
    page = None
    try:
        page = await context.new_page()
        for url in GEO_PAGE_ENDPOINTS:
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                raw = (await page.inner_text("body")).strip()
                data = json.loads(raw)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            country = data.get("country") or data.get("country_code") or data.get("country_name")
            if not country:
                continue
            return {
                "country": str(country)[:2].upper(),
                "ip": data.get("ip"),
                "city": data.get("city"),
                "timezone": data.get("timezone"),
            }
    except Exception:
        pass
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
    return await _request_geo(context, timeout)


async def check_proxy_geo(p: Proxy) -> bool:
    """Full-stack check: open a real browser through the proxy and read exit geo."""
    browser = await ensure_browser()
    context = None
    try:
        context = await browser.new_context(proxy=p.playwright(), locale="en-US")
        info = await context_geo(context)
        p.checked_at = datetime.utcnow().strftime("%H:%M:%S")
        if not info:
            proxy_pool.mark_dead(p, "geo check: no exit IP (tunnel/auth failure)")
            return False
        p.ip = info.get("ip") or p.ip
        p.country = info.get("country") or p.country
        p.city = info.get("city") or p.city
        p.timezone = info.get("timezone") or p.timezone
        proxy_pool.mark_ok(p)
        return True
    except Exception as e:
        proxy_pool.mark_dead(p, f"geo check: {type(e).__name__}: {e}")
        logger.warning("geo check failed %s: %s", p.display(), e)
        return False
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass


US_TIMEZONE = "America/New_York"

US_INIT_SCRIPT = """
(() => {
  try {
    Object.defineProperty(navigator, 'language', { get: () => 'en-US' });
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    Object.defineProperty(navigator, 'platform', { get: () => 'Win32' });
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch (e) {}
})();
"""


def _region_kwargs(force_us: bool) -> dict:
    """Browser fingerprint. When force_us is on the browser always presents as US,
    no matter which country the proxy actually exits from."""
    kw = dict(
        viewport={"width": 1280, "height": 900},
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        locale="en-US",
        accept_downloads=False,
    )
    if force_us:
        kw["timezone_id"] = US_TIMEZONE
        kw["geolocation"] = {"latitude": 40.7128, "longitude": -74.0060}
        kw["permissions"] = ["geolocation"]
    return kw


async def create_isolated_context(sess: UserSession) -> BrowserContext:
    browser = await ensure_browser()
    temp_dir = tempfile.mkdtemp(prefix=f"creem_{sess.user_id}_")
    sess.temp_dir = temp_dir

    prefer = (CONFIG.get("prefer_country") or "").upper()
    strict = bool(CONFIG.get("strict_geo") and prefer and CONFIG.get("use_proxy"))
    force_us = bool(CONFIG.get("force_us_region"))

    if strict and not proxy_pool.proxies:
        raise RuntimeError(
            "Geo Lock is ON but no proxies are configured. Add proxies via Proxy Pool, "
            "or disable Geo Lock in Settings (all countries are allowed by default)."
        )

    base = _region_kwargs(force_us)

    has_proxies = bool(proxy_pool.proxies)
    require_proxy = bool(CONFIG.get("require_proxy") and CONFIG.get("use_proxy") and has_proxies)

    candidates: List[Optional[Proxy]] = []
    if CONFIG["use_proxy"]:
        seen = set()
        pool_size = len(proxy_pool.healthy()) or 1
        rounds = max(2, min(8, pool_size))
        for _ in range(rounds):
            p = await proxy_pool.acquire()
            if p and p.key not in seen:
                seen.add(p.key)
                candidates.append(p)
    if not candidates and not require_proxy and not (strict and has_proxies):
        # direct allowed only when no proxies are configured (or require is off)
        candidates.append(None)

    last_err: Optional[Exception] = None
    for p in candidates:
        kwargs = dict(base)
        if p is not None:
            kwargs["proxy"] = p.playwright()
            if force_us:
                # override the proxy's real timezone with a US one
                kwargs["timezone_id"] = US_TIMEZONE
            elif p.timezone:
                kwargs["timezone_id"] = p.timezone
        try:
            context = await browser.new_context(**kwargs)
        except Exception as e:
            last_err = e
            if p is not None:
                logger.warning("proxy context failed (%s): %s", p.display(), e)
                proxy_pool.mark_fail(p, f"{type(e).__name__}: {e}")
            continue

        try:
            await context.add_init_script(US_INIT_SCRIPT)
        except Exception:
            pass

        info = await context_geo(context)
        country = (info or {}).get("country")
        if info and p is not None:
            p.ip = info.get("ip") or p.ip
            p.country = country or p.country
            p.city = info.get("city") or p.city
            p.timezone = info.get("timezone") or p.timezone

        # A proxy that cannot even complete a geo request is broken (tunnel/auth
        # failure). Never hand it to the checkout page — rotate instead.
        if p is not None and not info:
            try:
                await context.close()
            except Exception:
                pass
            proxy_pool.mark_dead(p, "no exit IP (tunnel/auth failure)")
            last_err = RuntimeError(f"proxy unverified / tunnel failed: {p.display()}")
            logger.warning("rejecting unverified proxy %s", p.display())
            continue

        if strict:
            if not country or country.upper() != prefer:
                try:
                    await context.close()
                except Exception:
                    pass
                if p is not None:
                    proxy_pool.mark_fail(p, f"exit country {country or 'unverified'}")
                last_err = RuntimeError(
                    f"exit country {country or 'unverified'} != {prefer}"
                )
                logger.warning(
                    "rejecting exit %s via %s", country, p.display() if p else "direct"
                )
                continue

        sess.context = context
        sess.proxy = p
        if p is not None:
            proxy_pool.mark_ok(p)
        return context

    if strict:
        raise RuntimeError(
            f"No proxy exits in {prefer}. Add {prefer} proxies or disable Geo Lock in Settings."
        )

    if require_proxy:
        reason = proxy_pool.last_error or (
            "no healthy proxies (all marked dead)" if has_proxies else "no proxies configured"
        )
        raise RuntimeError(
            "Proxy required but none worked. "
            f"Reason: {reason}. Add/repair proxies in Proxy Pool, run Geo Check, "
            "or turn off 'Require Proxy' in Settings."
        )

    # require_proxy OFF: final direct fallback (still presents US).
    try:
        context = await browser.new_context(**base)
        try:
            await context.add_init_script(US_INIT_SCRIPT)
        except Exception:
            pass
        sess.context = context
        sess.proxy = None
        return context
    except Exception as e:
        raise last_err or e


# ---------------------------------------------------------------------------
# Country + state selection (native <select> and Creem custom listbox)
# ---------------------------------------------------------------------------

async def select_country_native(page: Page) -> bool:
    for sel in COUNTRY_SELECT_SELECTORS:
        try:
            els = await page.query_selector_all(sel)
        except Exception:
            continue
        for el in els:
            try:
                if not await el.is_visible():
                    continue
                tag = await el.evaluate("e => e.tagName.toLowerCase()")
                if tag != "select":
                    continue
            except Exception:
                continue
            for attempt in (
                {"label": "United States"},
                {"value": "US"},
                {"label": re.compile(r"united\s*states", re.I)},
            ):
                try:
                    await el.select_option(**attempt)
                    await asyncio.sleep(0.4)
                    return True
                except Exception:
                    continue
    return False


async def force_united_states(page: Page) -> str:
    await dismiss_overlays(page)

    if await select_country_native(page):
        return "set_us"

    # Displayed as US but possibly never committed: still click + re-pick so the
    # change handler fires and dependent fields unlock. Remember the state for
    # the fallback return.
    displayed_us = False
    try:
        loc = page.locator(
            'button:has-text("United States"), [role="combobox"]:has-text("United States")'
        )
        if await loc.count() and await loc.first.is_visible():
            displayed_us = True
    except Exception:
        pass

    triggers = [
        'button:has-text("United States")',
        '[role="combobox"]:has-text("United States")',
        'button:has-text("Select country")',
        'button:has-text("Country")',
        '[role="combobox"]:has-text("Country")',
        '[aria-label*="country" i]',
        '[name*="country" i]',
        'div:has-text("Billing address") button',
    ]

    for t in triggers:
        try:
            loc = page.locator(t)
            n = await loc.count()
        except Exception:
            continue
        for k in range(min(n, 4)):
            try:
                el = loc.nth(k)
                if not await el.is_visible():
                    continue
                await el.click(timeout=3000)
                await asyncio.sleep(0.5)

                # searchable variant
                try:
                    s = page.locator(
                        'input[placeholder*="Search" i][placeholder*="countr" i], '
                        'input[placeholder*="Search countries" i], '
                        'input[placeholder*="Search" i]'
                    )
                    if await s.count() and await s.first.is_visible():
                        await s.first.fill("")
                        await s.first.type("United States", delay=15)
                        await asyncio.sleep(0.4)
                except Exception:
                    pass

                if await pick_option(page, ["United States", "United States of America", "US"]):
                    try:
                        await page.keyboard.press("Escape")
                    except Exception:
                        pass
                    return "set_us_custom"

                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
            except Exception:
                continue

    if displayed_us:
        return "already_us"
    try:
        if await page.get_by_text("United States", exact=True).count():
            return "already_us"
    except Exception:
        pass
    return "country_not_found"


async def first_enabled(page: Page, selectors: List[str]) -> Optional[ElementHandle]:
    for root in _roots(page):
        for sel in selectors:
            try:
                els = await root.query_selector_all(sel)
            except Exception:
                continue
            for el in els:
                try:
                    if await el.is_visible() and await el.is_enabled():
                        return el
                except Exception:
                    continue
    return None


async def find_country_trigger(page: Page) -> Optional[ElementHandle]:
    candidates = [
        'button:has-text("United States")',
        '[role="combobox"]:has-text("United States")',
        'button:has-text("Select country")',
        'button:has-text("Country")',
        '[role="combobox"]:has-text("Country")',
        '[aria-label*="country" i]',
        'button:has-text("United Kingdom")',
        'button:has-text("Canada")',
    ]
    for t in candidates:
        try:
            loc = page.locator(t)
            n = await loc.count()
        except Exception:
            continue
        for k in range(min(n, 4)):
            try:
                el = loc.nth(k)
                if await el.is_visible():
                    return el
            except Exception:
                continue
    return None


async def set_country_via(page: Page, name: str) -> bool:
    el = await find_country_trigger(page)
    if el is None:
        return False
    try:
        await el.click(timeout=3000)
        await asyncio.sleep(0.5)
        try:
            s = page.locator('input[placeholder*="Search" i]')
            if await s.count() and await s.first.is_visible():
                await s.first.fill("")
                await s.first.type(name, delay=15)
                await asyncio.sleep(0.35)
        except Exception:
            pass
        ok = await pick_option(page, [name])
        await asyncio.sleep(0.5)
        return ok
    except Exception:
        return False


ADDRESS_PROBES = [
    ['input[autocomplete="address-level2"]', 'input[name*="city" i]',
     'input[placeholder*="City" i]'],
    ['input[autocomplete="postal-code"]', 'input[name*="zip" i]',
     'input[name*="postal" i]', 'input[placeholder*="Postal" i]'],
    ['input[autocomplete="address-line1"]', 'input[name*="address" i]',
     'input[name*="street" i]'],
]


async def address_fields_present(page: Page) -> bool:
    for sels in ADDRESS_PROBES:
        if await first_enabled(page, sels):
            return True
    return False


async def ensure_address_visible(page: Page) -> bool:
    """Creem keeps the address block disabled until the country change actually
    commits. A pre-filled 'United States' often never fires onChange, so the
    block stays dead. Expand it, and if still dead, cycle country to force it."""
    if await address_fields_present(page):
        return True

    for label in ("Add billing address details", "Billing address details",
                  "Add address", "Enter address manually"):
        try:
            loc = page.get_by_text(label, exact=False)
            if await loc.count() and await loc.first.is_visible():
                await loc.first.click(timeout=2500)
                await asyncio.sleep(0.8)
                if await address_fields_present(page):
                    return True
        except Exception:
            continue

    # force a genuine change: other country -> United States
    if await set_country_via(page, "Canada"):
        await asyncio.sleep(0.6)
        await set_country_via(page, "United States")
        await asyncio.sleep(1.2)
        # make sure the cycle didn't strand us on Canada
        try:
            el = await find_country_trigger(page)
            if el is not None and "united states" not in norm(await el.inner_text()):
                await set_country_via(page, "United States")
                await asyncio.sleep(0.8)
        except Exception:
            pass

    return await address_fields_present(page)


async def select_state(page: Page, abbr: str, full: str) -> bool:
    # 1) native select
    try:
        els = await page.query_selector_all(
            'select[name*="state" i], select[id*="state" i], '
            'select[autocomplete="address-level1"], select[name*="province" i]'
        )
    except Exception:
        els = []
    for el in els:
        try:
            if not await el.is_visible():
                continue
            tag = await el.evaluate("e => e.tagName.toLowerCase()")
            if tag != "select":
                continue
        except Exception:
            continue
        for attempt in (
            {"label": full},
            {"value": abbr},
            {"label": abbr},
            {"label": re.compile(rf"^{re.escape(full)}$", re.I)},
            {"label": re.compile(re.escape(full), re.I)},
        ):
            try:
                await el.select_option(**attempt)
                await asyncio.sleep(0.35)
                return True
            except Exception:
                continue

    # 2) custom dropdown ("State" placeholder button)
    triggers = [
        '[role="combobox"]:has-text("State")',
        'button:has-text("State")',
        'div[role="button"]:has-text("State")',
        'button:has-text("Select state")',
        '[aria-label*="state" i]',
        '[name*="state" i][role="combobox"]',
    ]
    trigger = None
    for t in triggers:
        try:
            loc = page.locator(t)
            n = await loc.count()
        except Exception:
            continue
        for k in range(min(n, 4)):
            try:
                el = loc.nth(k)
                if await el.is_visible():
                    trigger = el
                    break
            except Exception:
                continue
        if trigger is not None:
            break

    if trigger is None:
        return False

    try:
        await trigger.click(timeout=3000)
        await asyncio.sleep(0.5)
        try:
            await page.wait_for_selector('[role="option"], [role="listbox"]', timeout=4000)
        except Exception:
            pass

        # optional search box inside the dropdown
        try:
            s = page.locator('input[placeholder*="Search" i]')
            if await s.count() and await s.first.is_visible():
                await s.first.fill("")
                await s.first.type(full, delay=15)
                await asyncio.sleep(0.35)
        except Exception:
            pass

        picked = await pick_option(page, [full, abbr])

        # virtualized list / no rendered option? drive it with the keyboard
        if not picked:
            try:
                await page.keyboard.type(full, delay=30)
                await asyncio.sleep(0.4)
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.45)
                txt = norm(await trigger.inner_text())
                if full.lower() in txt or re.search(rf"\b{re.escape(abbr)}\b", txt, re.I):
                    return True
            except Exception:
                pass
            # arrow-navigate from the top and confirm
            try:
                await page.keyboard.press("Home")
                for _ in range(60):
                    await page.keyboard.press("ArrowDown")
                await page.keyboard.press("Enter")
                await asyncio.sleep(0.4)
                txt = norm(await trigger.inner_text())
                if full.lower() in txt or re.search(rf"\b{re.escape(abbr)}\b", txt, re.I):
                    return True
            except Exception:
                pass
            if not picked:
                return False

        # verify the trigger now shows the selection
        try:
            txt = norm(await trigger.inner_text())
            if full.lower() in txt or re.search(rf"\b{re.escape(abbr)}\b", txt, re.I):
                return True
        except Exception:
            pass
        return True
    except Exception as e:
        logger.debug("state select: %s", e)
        return False


# ---------------------------------------------------------------------------
# Billing form fill
# ---------------------------------------------------------------------------

async def fill_street_fallback(page: Page, value: str) -> bool:
    """When the street input has no usable attributes, take the first empty
    text input that is not one of the known fields."""
    try:
        els = await page.query_selector_all('input[type="text"], input:not([type])')
    except Exception:
        return False
    skip = (
        "email", "name", "city", "zip", "postal", "state", "country",
        "search", "card", "cvc", "cvv", "expir", "phone", "company",
        "vat", "coupon", "promo",
    )
    for el in els:
        try:
            if not await el.is_visible():
                continue
            meta = " ".join([
                (await el.get_attribute("placeholder") or ""),
                (await el.get_attribute("name") or ""),
                (await el.get_attribute("id") or ""),
                (await el.get_attribute("autocomplete") or ""),
            ]).lower()
            if any(w in meta for w in skip):
                continue
            if await el.input_value():
                continue
            if await fill_value(el, value) and await verify_value(el, value):
                return True
        except Exception:
            continue
    return False


async def fill_billing_positional(page: Page, ident: dict, res: Dict[str, bool]) -> Dict[str, bool]:
    """Last-resort layer: map empty inputs to billing values by declared role,
    then by visual order. This is what saves the fields whose attributes are
    generated/absent (Creem's React form)."""
    root = await pick_form_root(page)
    items = await collect_inputs(root)
    items = [i for i in items if not any(w in i["meta"] for w in CARD_META_WORDS)]
    if not items:
        return res

    street_line = ident["street"]
    if ident.get("apartment"):
        street_line = f"{street_line}, {ident['apartment']}"

    values = {
        "email": ident["email"],
        "name": ident["full_name"],
        "street": street_line,
        "city": ident["city"],
        "zip": ident["zip"],
    }

    def role_of(meta: str) -> Optional[str]:
        if "email" in meta or "e-mail" in meta:
            return "email"
        if any(w in meta for w in ("postal", "zip", "postcode")):
            return "zip"
        if any(w in meta for w in ("city", "town", "locality")):
            return "city"
        if any(w in meta for w in ("address", "street", "line 1", "line1", "address1")):
            return "street"
        if "name" in meta:
            return "name"
        return None

    empties = [i for i in items if not i["value"]]
    used = set()

    # pass 1 — declared role from placeholder/aria/name/id
    for it in empties:
        if any(w in it["meta"] for w in NON_BILLING_WORDS):
            continue
        role = role_of(it["meta"])
        if not role or res.get(role):
            continue
        if role == "name":
            parts = ident["full_name"].split()
            if "first" in it["meta"] and "last" not in it["meta"]:
                val = parts[0]
            elif any(w in it["meta"] for w in ("last", "surname", "family")):
                val = parts[-1]
            else:
                val = values["name"]
        else:
            val = values[role]
        if await fill_value(it["el"], val) and await verify_value(it["el"], val):
            res[role] = True
            used.add(id(it))

    # pass 2 — visual order for still-unknown empties
    pending = [k for k in ("email", "name", "street", "city", "zip") if not res.get(k)]
    if pending:
        remaining = [
            i for i in empties
            if id(i) not in used
            and not i["value"]
            and not any(w in i["meta"] for w in CARD_META_WORDS)
            and not any(w in i["meta"] for w in NON_BILLING_WORDS)
        ]
        for it, role in zip(remaining, pending):
            val = values[role]
            if await fill_value(it["el"], val) and await verify_value(it["el"], val):
                res[role] = True

    return res


async def fill_us_form(page: Page, ident: dict) -> Dict[str, bool]:
    res: Dict[str, bool] = {}
    res["address_block"] = await address_fields_present(page)

    # State goes FIRST: Creem re-renders the address block when the state
    # changes, which can wipe anything typed before the pick.
    res["state"] = await select_state(page, ident["state"], ident["state_full"])
    for _ in range(2):
        if res["state"]:
            break
        await asyncio.sleep(0.8)
        res["state"] = await select_state(page, ident["state"], ident["state_full"])
    await asyncio.sleep(0.6)

    res["email"] = await fill_verified(
        page,
        [
            'input[type="email"]',
            'input[autocomplete="email"]',
            'input[name*="email" i]',
            'input[id*="email" i]',
            'input[placeholder*="email" i]',
            'input[placeholder*="E-mail" i]',
        ],
        ident["email"], name="email",
    )

    res["name"] = await fill_verified(
        page,
        [
            'input[autocomplete="name"]',
            'input[name="name"]',
            'input[name*="fullname" i]',
            'input[name*="full_name" i]',
            'input[placeholder*="Full name" i]',
            'input[placeholder*="name" i]',
        ],
        ident["full_name"], name="name",
    )
    if not res["name"]:
        parts = ident["full_name"].split(None, 1)
        if len(parts) == 2:
            first_ok = await fill_verified(
                page,
                ['input[autocomplete="given-name"]', 'input[name*="first" i]',
                 'input[placeholder*="First name" i]'],
                parts[0], name="first",
            )
            last_ok = await fill_verified(
                page,
                ['input[autocomplete="family-name"]', 'input[name*="last" i]',
                 'input[placeholder*="Last name" i]'],
                parts[1], name="last",
            )
            res["name"] = first_ok and last_ok

    street_line = ident["street"]
    if ident.get("apartment"):
        street_line = f"{street_line}, {ident['apartment']}"

    res["street"] = await fill_verified(
        page,
        [
            'input[autocomplete="address-line1"]',
            'input[name*="address1" i]',
            'input[name*="address" i]',
            'input[name*="street" i]',
            'input[id*="address" i]',
            'input[id*="street" i]',
            'input[placeholder*="Address" i]',
            'input[placeholder*="Street" i]',
        ],
        street_line, name="street",
    )
    if not res["street"]:
        res["street"] = await fill_street_fallback(page, street_line)

    # city/zip are enabled after the state pick (done at the top)
    await asyncio.sleep(0.9)

    res["city"] = await fill_verified(
        page,
        [
            'input[autocomplete="address-level2"]',
            'input[name*="city" i]',
            'input[id*="city" i]',
            'input[placeholder*="City" i]',
        ],
        ident["city"], name="city",
    )
    if not res["city"]:
        await asyncio.sleep(1.0)
        res["city"] = await fill_verified(
            page,
            ['input[autocomplete="address-level2"]', 'input[name*="city" i]',
             'input[id*="city" i]', 'input[placeholder*="City" i]'],
            ident["city"], name="city(retry)",
        )

    res["zip"] = await fill_verified(
        page,
        [
            'input[autocomplete="postal-code"]',
            'input[name*="zip" i]',
            'input[name*="postal" i]',
            'input[id*="zip" i]',
            'input[id*="postal" i]',
            'input[placeholder*="Postal" i]',
            'input[placeholder*="ZIP" i]',
        ],
        ident["zip"], name="zip",
    )
    if not res["zip"]:
        await asyncio.sleep(1.0)
        res["zip"] = await fill_verified(
            page,
            ['input[autocomplete="postal-code"]', 'input[name*="zip" i]',
             'input[name*="postal" i]', 'input[id*="zip" i]',
             'input[id*="postal" i]', 'input[placeholder*="Postal" i]',
             'input[placeholder*="ZIP" i]'],
            ident["zip"], name="zip(retry)",
        )

    # positional fallback for any field the attribute selectors could not see
    if not all(res.get(k) for k in ("email", "name", "street", "city", "zip")):
        res = await fill_billing_positional(page, ident, res)

    res["address_block"] = await address_fields_present(page) or res.get("address_block", False)
    return res


def format_fill(res: Dict[str, bool]) -> str:
    parts = []
    for k in ("email", "name", "street", "state", "city", "zip"):
        if k in ("street", "state", "city", "zip") and not res.get("address_block"):
            parts.append(f"{k}=n/a")
        else:
            parts.append(f"{k}={'ok' if res.get(k) else 'FAIL'}")
    return " ".join(parts)


async def click_continue_to_payment(page: Page) -> str:
    texts = ["Continue to payment", "Continue to Payment", "Continue", "Next", "Proceed"]
    for t in texts:
        try:
            btn = page.get_by_role("button", name=re.compile(rf"^{re.escape(t)}$", re.I))
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click(timeout=6000)
                try:
                    await page.wait_for_load_state("networkidle", timeout=18000)
                except Exception:
                    await asyncio.sleep(2.5)
                return "ok"
        except Exception:
            continue
    for sel in ['button:has-text("Continue to payment")', 'button:has-text("Continue")',
                'button[type="submit"]']:
        try:
            el = await page.query_selector(sel)
            if el and await el.is_visible():
                await el.click()
                await asyncio.sleep(2.5)
                return "ok"
        except Exception:
            continue
    return "continue_btn_not_found"


# ---------------------------------------------------------------------------
# Card form
# ---------------------------------------------------------------------------

async def select_card_method(page: Page) -> bool:
    # fields already visible => card is already the active method; don't toggle it
    el, _ = await find_first(page, CARD_NUMBER_SELECTORS)
    if el is not None:
        return True
    try:
        loc = page.get_by_text("Card", exact=True)
        if await loc.count() > 0:
            await loc.first.click()
            await asyncio.sleep(0.6)
            return True
    except Exception:
        pass
    try:
        el = await page.query_selector('button:has-text("Card"), [data-testid*="card"]')
        if el and await el.is_visible():
            await el.click()
            await asyncio.sleep(0.5)
            return True
    except Exception:
        pass
    return False


async def fill_expiry(page: Page, exp: str) -> bool:
    parsed = normalize_exp(exp)
    if not parsed:
        return False
    mm, yy = parsed
    combined = f"{mm}{yy}"

    # --- split MM / YY inputs ---
    mm_el, _ = await find_first(page, CARD_MM_SELECTORS)
    yy_el, _ = await find_first(page, CARD_YY_SELECTORS)
    if mm_el is not None and yy_el is not None:
        a = await fill_value(mm_el, mm, delay=40)
        b = await fill_value(yy_el, yy, delay=40)
        if a and b:
            ok_a = await verify_value(mm_el, mm, numeric=True, min_len=1)
            ok_b = await verify_value(yy_el, yy, numeric=True, min_len=2)
            if ok_a and ok_b:
                return True

    el, _ = await find_first(page, CARD_EXP_SELECTORS)
    if el is None:
        return False

    strategies = [combined, f"{mm}/{yy}", combined]
    for payload in strategies:
        if not await fill_value(el, payload, delay=45):
            continue
        await asyncio.sleep(0.15)
        if await verify_value(el, combined, numeric=True, min_len=4):
            return True
        # last chance: month then year within the same masked field
        try:
            await el.click(timeout=1500)
            await el.press("Control+A")
            await el.press("Backspace")
            await el.type(mm, delay=70)
            await asyncio.sleep(0.1)
            await el.type(yy, delay=70)
            if await verify_value(el, combined, numeric=True, min_len=4):
                return True
        except Exception:
            pass
    return False


SUCCESS_WORDS = (
    "thank you for your purchase", "payment successful", "payment complete",
    "payment received", "order confirmed", "order complete", "purchase complete",
)
DECLINE_WORDS = (
    "card was declined", "card declined", "payment declined", "declined",
    "insufficient funds", "do not honor", "payment failed", "transaction failed",
    "unable to process", "could not be processed",
)
THREEDS_WORDS = (
    "3d secure", "3-d secure", "3ds", "verify your payment",
    "authentication code", "one-time password", "enter the code",
)


async def visible_errors(page: Page) -> str:
    out: List[str] = []
    for sel in ('[role="alert"]', '[data-testid*="error" i]', '[class*="error" i]'):
        try:
            els = await page.query_selector_all(sel)
        except Exception:
            continue
        for el in els:
            try:
                if not await el.is_visible():
                    continue
                t = (await el.inner_text()).strip()
                if t and len(t) < 200 and t not in out:
                    out.append(t)
            except Exception:
                continue
    return " | ".join(out[:3])


async def detect_outcome(page: Page, timeout: float = 15.0) -> Tuple[str, str]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            body = norm(await page.inner_text("body"))
        except Exception:
            body = ""
        url = (page.url or "").lower()
        if any(w in body for w in DECLINE_WORDS):
            err = await visible_errors(page)
            return "declined", err
        if any(w in body for w in THREEDS_WORDS):
            return "3ds", ""
        if any(w in body for w in SUCCESS_WORDS) or any(
            w in url for w in ("/success", "thank", "confirmation", "complete")
        ):
            return "success", ""
        err = await visible_errors(page)
        if err:
            return "error", err
        await asyncio.sleep(1.0)
    return "unknown", ""


async def fill_card_and_pay(page: Page, number: str, exp: str, cvv: str, holder: str) -> dict:
    report = {"number": False, "exp": False, "cvv": False, "holder": False,
              "pay_clicked": False, "note": ""}

    parsed = normalize_exp(exp)
    mm, yy = parsed if parsed else ("", "")
    combined = f"{mm}{yy}"

    await select_card_method(page)
    await asyncio.sleep(0.7)
    await wait_for_any(page, CARD_NUMBER_SELECTORS, timeout_ms=10000)

    # --- card number ---
    number_el, number_root = await find_first(page, CARD_NUMBER_SELECTORS)
    if number_el is None:
        root = await pick_form_root(page)
        items = await collect_inputs(root)
        if items:
            number_el, number_root = items[0]["el"], root

    if number_el is not None:
        report["number"] = await fill_value(number_el, number, delay=20) and await verify_value(
            number_el, number, numeric=True, min_len=13
        )
        if not report["number"]:
            await fill_value(number_el, number, delay=45)
            report["number"] = await verify_value(
                number_el, number, numeric=True, min_len=13
            )

    # --- positional map of the card fields ---
    # Creem renders the expiry as TWO inputs with a static "/" between them, so
    # attribute typing puts "11/28" into the month box and loses the year.
    # Reading the rendered geometry resolves split vs combined vs cvv reliably.
    exp_split: List[dict] = []
    exp_single: Optional[dict] = None
    cvv_item: Optional[dict] = None
    holder_el: Optional[ElementHandle] = None
    if number_el is not None and number_root is not None:
        try:
            num_box = await number_el.bounding_box()
            items = await collect_inputs(number_root)
            below = []
            for it in items:
                b = it["box"]
                if num_box and abs(b["y"] - num_box["y"]) < 3 and abs(b["x"] - num_box["x"]) < 3:
                    continue
                if num_box and b["y"] > num_box["y"] + max(2.0, num_box["height"] * 0.4):
                    below.append(it)
            rows = group_rows(below)
            for row in rows:
                if not exp_split and exp_single is None:
                    if len(row) >= 3:
                        exp_split = [row[0], row[1]]
                        cvv_item = row[2]
                        continue
                    if len(row) == 2:
                        exp_single = row[0]
                        cvv_item = row[1]
                        continue
                    if len(row) == 1:
                        exp_single = row[0]
                        continue
                if cvv_item is None and len(row) == 1:
                    cvv_item = row[0]
            used = set()
            for it in exp_split:
                used.add(id(it))
            if exp_single is not None:
                used.add(id(exp_single))
            if cvv_item is not None:
                used.add(id(cvv_item))
            rest = [it for it in below if id(it) not in used]
            if rest:
                holder_el = rest[-1]["el"]
        except Exception as e:
            logger.debug("card positional map: %s", e)

    # --- expiry ---
    if exp_split:
        a = await fill_value(exp_split[0]["el"], mm, delay=45)
        b = await fill_value(exp_split[1]["el"], yy, delay=45)
        report["exp"] = (
            a and b
            and await verify_value(exp_split[0]["el"], mm, numeric=True, min_len=1)
            and await verify_value(exp_split[1]["el"], yy, numeric=True, min_len=2)
        )
        if not report["exp"]:
            await fill_value(exp_split[0]["el"], mm, delay=65)
            await fill_value(exp_split[1]["el"], yy, delay=65)
            report["exp"] = (
                await verify_value(exp_split[0]["el"], mm, numeric=True, min_len=1)
                and await verify_value(exp_split[1]["el"], yy, numeric=True, min_len=2)
            )
    else:
        report["exp"] = await fill_expiry(page, exp)
        if not report["exp"] and exp_single is not None and combined:
            for payload in (combined, f"{mm}/{yy}"):
                if await fill_value(exp_single["el"], payload, delay=50) and await verify_value(
                    exp_single["el"], combined, numeric=True, min_len=4
                ):
                    report["exp"] = True
                    break

    # --- cvv ---
    cvv_ok = False
    if cvv_item is not None:
        cvv_ok = await fill_value(cvv_item["el"], cvv, delay=35) and await verify_value(
            cvv_item["el"], cvv, numeric=True, min_len=3
        )
        if not cvv_ok:
            await fill_value(cvv_item["el"], cvv, delay=55)
            cvv_ok = await verify_value(cvv_item["el"], cvv, numeric=True, min_len=3)
    if not cvv_ok:
        el, _ = await find_first(page, CARD_CVV_SELECTORS)
        if el is not None:
            cvv_ok = await fill_value(el, cvv, delay=35) and await verify_value(
                el, cvv, numeric=True, min_len=3
            )
            if not cvv_ok:
                await fill_value(el, cvv, delay=55)
                cvv_ok = await verify_value(el, cvv, numeric=True, min_len=3)
    report["cvv"] = cvv_ok

    # --- cardholder ---
    el, _ = await find_first(page, CARD_NAME_SELECTORS)
    if el is None and holder_el is not None:
        el = holder_el
    if el is not None:
        report["holder"] = await fill_value(el, holder, delay=35) and await verify_value(
            el, holder.split(" ")[0]
        )

    await asyncio.sleep(0.5)

    # if the form shouted about expiry, retry it once
    try:
        if await page.get_by_text(re.compile(r"invalid\s+expir", re.I)).count():
            if await fill_expiry(page, exp):
                report["exp"] = True
    except Exception:
        pass

    # --- pay ---
    patterns = [r"Pay\s*\$[\d.,]+", r"Pay\s*now", r"^Pay$", r"Complete\s*payment", r"Submit"]
    for pat in patterns:
        try:
            btn = page.get_by_role("button", name=re.compile(pat, re.I))
            if await btn.count() > 0 and await btn.first.is_visible():
                await btn.first.click(timeout=6000)
                await asyncio.sleep(2.0)
                report["pay_clicked"] = True
                break
        except Exception:
            continue
    if not report["pay_clicked"]:
        for sel in ['button:has-text("Pay $")', 'button:has-text("Pay")',
                    'button[type="submit"]', '[data-testid*="pay"]', '[data-testid*="submit"]']:
            try:
                el = await page.query_selector(sel)
                if el and await el.is_visible():
                    await el.click()
                    await asyncio.sleep(2.0)
                    report["pay_clicked"] = True
                    break
            except Exception:
                continue

    # --- verdict ---
    if report["pay_clicked"]:
        verdict, detail = await detect_outcome(page)
    else:
        verdict, detail = "not_submitted", await visible_errors(page)
    report["verdict"] = verdict
    report["detail"] = detail
    try:
        report["url"] = page.url
    except Exception:
        report["url"] = ""

    return report


# ---------------------------------------------------------------------------
# Checkout orchestration
# ---------------------------------------------------------------------------

TUNNEL_MARKERS = (
    "ERR_TUNNEL", "ERR_PROXY", "ERR_SOCKS", "ERR_CONNECTION",
    "ERR_TIMED_OUT", "ERR_EMPTY_RESPONSE", "ERR_NAME_NOT_RESOLVED",
    "ERR_HTTP2", "ERR_NETWORK", "ERR_CERT",
)


async def close_sess_context(sess: UserSession):
    ctx = sess.context
    sess.context = None
    sess.page = None
    if ctx is not None:
        try:
            await ctx.close()
        except Exception:
            pass


async def open_page_with_retry(sess: UserSession, url: str, status_cb, attempts: int = 4) -> Page:
    """Open a page, rotating proxies when the tunnel/connection fails.

    ERR_TUNNEL_CONNECTION_FAILED means the proxy refused/could not open the
    tunnel (bad auth, dead port, blocked domain). We kill that proxy and try
    the next one instead of aborting the whole checkout.
    """
    last_err: Optional[Exception] = None
    for attempt in range(1, attempts + 1):
        context = await create_isolated_context(sess)
        page = await context.new_page()
        sess.page = page
        if sess.proxy:
            await status_cb(
                f"Proxy exit: {sess.proxy.country or '?'} "
                f"{sess.proxy.ip or ''} ({sess.proxy.display()})"
            )
        else:
            await status_cb("Network: direct (no proxy)")
        if CONFIG.get("force_us_region"):
            await status_cb("Region spoof: US (timezone/locale/geolocation)")
        await status_cb(f"Opening checkout page… (attempt {attempt}/{attempts})")
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            return page
        except PlaywrightError as e:
            last_err = e
            msg = str(e)
            fatal = any(k in msg for k in TUNNEL_MARKERS)
            logger.warning("goto failed (attempt %d): %s", attempt, msg.splitlines()[0])
            if fatal and attempt < attempts:
                if sess.proxy is not None:
                    await status_cb(
                        f"Proxy failed ({sess.proxy.display()}) — rotating to next…"
                    )
                    proxy_pool.mark_dead(sess.proxy)
                else:
                    await status_cb("Connection failed — retrying…")
                await close_sess_context(sess)
                await asyncio.sleep(1.0)
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < attempts:
                await status_cb(f"Open failed ({type(e).__name__}) — retrying…")
                await close_sess_context(sess)
                await asyncio.sleep(1.0)
                continue
            raise
    raise last_err or RuntimeError("could not open checkout page")


async def run_us_checkout(sess: UserSession, url: str, status_cb) -> str:
    sess.stage = Stage.OPENING
    try:
        page = await open_page_with_retry(sess, url, status_cb)
        try:
            await page.wait_for_load_state("networkidle", timeout=20000)
        except Exception:
            await asyncio.sleep(2)

        await dismiss_overlays(page)

        await status_cb("Step 1/4 — Selecting United States…")
        country_result = await force_united_states(page)
        if country_result not in ("already_us", "set_us", "set_us_custom"):
            await status_cb(f"Country warning: {country_result} — continuing")
        else:
            await status_cb(f"Country locked: United States ({country_result})")
        await asyncio.sleep(1.2)
        if not await ensure_address_visible(page):
            await status_cb("Address block not visible — forcing country re-select…")
            await asyncio.sleep(0.8)

        ident = generate_us_identity()
        sess.identity = ident
        apt = f", {ident['apartment']}" if ident.get("apartment") else ""
        await status_cb(
            "Step 2/4 — Generated US test identity:\n"
            f"• {ident['full_name']}\n"
            f"• {ident['email']}\n"
            f"• {ident['street']}{apt}\n"
            f"• {ident['city']}, {ident['state']} {ident['zip']}"
        )

        sess.stage = Stage.FILLING
        await status_cb("Step 3/4 — Filling form (verify-retry)…")
        fill = await fill_us_form(page, ident)
        await status_cb(f"Fill result: {format_fill(fill)}")

        # A checkout without a billing-address block is valid (no tax/shipping
        # for that product). Only treat address fields as required when the
        # block actually rendered, which stops the false FAIL spam.
        if fill.get("address_block"):
            critical = ["email", "name", "street", "state", "city", "zip"]
        else:
            critical = ["email", "name"]
            await status_cb("No address block on this checkout — contact fields only.")

        if any(not fill.get(k) for k in critical):
            await status_cb("Retry pass on failed fields…")
            retry = await fill_us_form(page, ident)
            for k in critical:
                fill[k] = fill.get(k) or retry.get(k)
            fill["address_block"] = fill.get("address_block") or retry.get("address_block")
            await status_cb(f"Fill result (final): {format_fill(fill)}")
            if any(not fill.get(k) for k in critical):
                inv = await inventory_text(page)
                await status_cb("Field inventory (auto):\n" + inv[:3000])

        await status_cb("Step 4/4 — Clicking Continue to payment…")
        cont = await click_continue_to_payment(page)
        if cont != "ok":
            return f"Continue failed: {cont}"

        sess.stage = Stage.PAYMENT
        await status_cb(
            "Payment page reached.\n\n"
            "Ab apna card bhejo ek line mein:\n"
            "4111111111111111 12/28 123\n"
            "ya\n"
            "4111...|12/28|123"
        )
        return "ok"
    except PlaywrightTimeout:
        return "Timeout loading page"
    except Exception as e:
        logger.error("run_us_checkout: %s\n%s", e, traceback.format_exc())
        return f"Error: {type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# Telegram GUI
# ---------------------------------------------------------------------------

def esc(x) -> str:
    return html.escape(str(x), quote=False)


def mask_card(num: str) -> str:
    d = digits(num)
    if len(d) < 8:
        return d
    return f"{d[:6]} •••• {d[-4:]}"


def kb_main() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 New Checkout", callback_data="menu:new"),
         InlineKeyboardButton("📊 Status", callback_data="menu:status")],
        [InlineKeyboardButton("🌐 Proxy Pool", callback_data="menu:proxy"),
         InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ])


def kb_back() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅ Back", callback_data="menu:home")]])


def kb_cancel() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛑 Cancel & Close", callback_data="menu:cancel")],
    ])


def kb_proxy() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add / Paste", callback_data="proxy:add"),
         InlineKeyboardButton("🔑 Webshare", callback_data="proxy:webshare")],
        [InlineKeyboardButton("🔌 Test All", callback_data="proxy:test"),
         InlineKeyboardButton("🌍 Geo Check", callback_data="proxy:geo")],
        [InlineKeyboardButton("🔄 Refresh", callback_data="proxy:list")],
        [InlineKeyboardButton("🧹 Remove Dead", callback_data="proxy:clear"),
         InlineKeyboardButton("🗑 Wipe All", callback_data="proxy:wipe")],
        [InlineKeyboardButton("⬅ Back", callback_data="menu:home")],
    ])


def kb_settings() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"Proxy: {'ON' if CONFIG['use_proxy'] else 'OFF'}", callback_data="cfg:proxy")],
        [InlineKeyboardButton(
            f"Browser: {'headless' if CONFIG['headless'] else 'visible'}",
            callback_data="cfg:headless")],
        [InlineKeyboardButton(
            f"Autotest: {'ON' if CONFIG['autotest'] else 'OFF'}", callback_data="cfg:autotest")],
        [InlineKeyboardButton(
            f"Require Proxy: {'ON' if CONFIG.get('require_proxy') else 'OFF'}",
            callback_data="cfg:require")],
        [InlineKeyboardButton(
            f"US Region Spoof: {'ON' if CONFIG.get('force_us_region') else 'OFF'}",
            callback_data="cfg:region")],
        [InlineKeyboardButton(
            f"Rotation: {CONFIG.get('rotation', 'session')}"
            + (f" ({CONFIG['rotate_every']})" if CONFIG.get('rotation') == 'every_n' else ""),
            callback_data="cfg:rotation")],
        [InlineKeyboardButton(
            f"Strict Geo: {'ON' if CONFIG['strict_geo'] else 'OFF'}",
            callback_data="cfg:geo")],
        [InlineKeyboardButton("⬅ Back", callback_data="menu:home")],
    ])


def mode_text() -> str:
    healthy = len(proxy_pool.healthy())
    if not CONFIG["use_proxy"]:
        return "direct (proxy disabled)"
    if not healthy:
        return "direct (no healthy proxy)"
    rot = CONFIG.get("rotation", "session")
    return f"proxy {rot} ({healthy} healthy)"


def main_text() -> str:
    return (
        "<b>🌐 CREEM CHECKOUT BOT</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Sessions: <b>{len(sessions)}</b>\n"
        f"Proxy pool: <b>{len(proxy_pool.healthy())}/{len(proxy_pool.proxies)}</b>\n"
        f"Network: <b>{esc(mode_text())}</b>\n"
        f"Pool: <b>{esc(proxy_diag())}</b>\n"
        f"Browser: <b>{'headless' if CONFIG['headless'] else 'visible'}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send a Creem checkout URL, or tap a button."
    )


def proxy_text() -> str:
    ps = proxy_pool.proxies
    healthy = [p for p in ps if p.ok]
    by: Dict[str, int] = {}
    for p in ps:
        by[p.scheme] = by.get(p.scheme, 0) + 1
    countries: Dict[str, int] = {}
    for p in healthy:
        c = (p.country or "??").upper()
        countries[c] = countries.get(c, 0) + 1
    lines = [
        "<b>🌐 PROXY POOL</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"total <b>{len(ps)}</b> · healthy <b>{len(healthy)}</b> · dead <b>{len(ps) - len(healthy)}</b>",
        " ".join(f"{k}:{v}" for k, v in sorted(by.items())) or "no proxies loaded",
        "countries: " + (" ".join(f"{k}:{v}" for k, v in sorted(countries.items())) or "not geo-checked"),
        f"network: <b>{esc(mode_text())}</b>",
        f"rotation: <b>{esc(CONFIG.get('rotation', 'session'))}</b>"
        + (f" · every {CONFIG['rotate_every']}" if CONFIG.get('rotation') == 'every_n' else ""),
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    shown = sorted(healthy, key=lambda p: (p.latency_ms is None, p.latency_ms or 999999))[:12]
    for i, p in enumerate(shown, 1):
        ms = f" {p.latency_ms}ms" if p.latency_ms is not None else ""
        geo = f" [{esc(p.country)}]" if p.country else ""
        lines.append(f"{i}. <code>{esc(p.display())}</code> ✓{geo}{ms} · used {p.uses}")
    dead = [p for p in ps if not p.ok][:5]
    if dead:
        lines.append("")
        lines.append("<b>dead:</b>")
        for p in dead:
            why = f" — {esc(p.error)}" if p.error else ""
            lines.append(f"• <code>{esc(p.display())}</code>{why}")
    if proxy_pool.last_error and not healthy:
        lines.append("")
        lines.append(f"last error: <code>{esc(proxy_pool.last_error)}</code>")
    if not ps:
        lines.append("No proxies yet. Add lines or fetch Webshare.")
    return "\n".join(lines)


def settings_text() -> str:
    rot = CONFIG.get("rotation", "session")
    rot_line = rot + (f" every {CONFIG['rotate_every']} use(s)" if rot == "every_n" else "")
    return (
        "<b>⚙️ SETTINGS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Proxy routing: <b>{'ON' if CONFIG['use_proxy'] else 'OFF'}</b>\n"
        f"Browser mode: <b>{'headless' if CONFIG['headless'] else 'visible'}</b>\n"
        f"Startup autotest: <b>{'ON' if CONFIG['autotest'] else 'OFF'}</b>\n"
        f"Rotation: <b>{esc(rot_line)}</b>\n"
        f"Require proxy: <b>{'ON' if CONFIG.get('require_proxy') else 'OFF'}</b>\n"
        f"US region spoof: <b>{'ON' if CONFIG.get('force_us_region') else 'OFF'}</b>\n"
        f"Strict geo ({CONFIG.get('prefer_country') or '—'} only): "
        f"<b>{'ON' if CONFIG['strict_geo'] else 'OFF'}</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>All countries are allowed</b> by default. Proxies whose exit is "
        f"{CONFIG.get('prefer_country') or 'the target country'} are preferred, "
        "others still work.\n"
        "US region spoof forces US timezone/locale/geolocation so the checkout "
        "shows United States even on a non-US proxy.\n"
        "Require proxy ON = if proxies are configured, checkout never falls back "
        "to a direct IP. It fails with the proxy error instead.\n"
        "Strict geo ON rejects any non-matching exit (old behaviour)."
    )


def help_text() -> str:
    return (
        "<b>❓ HELP</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Flow</b>\n"
        "1. Send checkout URL\n"
        "2. Bot picks country, fills contact/address, continues\n"
        "3. Send card, bot fills and pays, reports verdict\n\n"
        "<b>Proxy formats</b>\n"
        "<code>host:port</code>\n"
        "<code>host:port:user:pass</code>\n"
        "<code>user:pass@host:port</code>\n"
        "<code>socks5://host:port</code>\n"
        "<code>http://user:pass@host:port</code>\n\n"
        "<b>Webshare</b>\n"
        "Proxy Pool → 🔑 Webshare → paste API token.\n"
        "Imports all countries; US exits are preferred automatically.\n\n"
        "<b>Rotation</b>\n"
        "Settings → Rotation cycles: session · on_fail · every_n · off.\n"
        "Each checkout gets a fresh proxy; dead ones are skipped automatically.\n\n"
        "<b>Region</b>\n"
        "US region spoof forces US timezone/locale/geolocation, so the checkout\n"
        "shows United States even when the proxy exits from another country.\n\n"
        "<b>Card formats</b>\n"
        "<code>number|MM|YYYY|CVV</code>\n"
        "<code>number MM/YY CVV</code>\n\n"
        "<b>Commands</b>  /start /status /proxy /dump /cancel"
    )


def proxy_diag() -> str:
    """Human-readable reason why a checkout would use direct or a proxy."""
    if not CONFIG.get("use_proxy"):
        return "proxy disabled in Settings"
    ps = proxy_pool.proxies
    if not ps:
        return "no proxies configured — add via Proxy Pool / Webshare"
    healthy = proxy_pool.healthy()
    if not healthy:
        detail = proxy_pool.last_error or "run Geo Check to retest"
        return f"all {len(ps)} proxies dead — {detail}"
    return f"{len(healthy)}/{len(ps)} healthy"


def status_text(uid: int) -> str:
    sess = sessions.get(uid)
    lines = [
        "<b>📊 STATUS</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Active sessions: <b>{len(sessions)}</b>",
        f"Browser: <b>{'headless' if CONFIG['headless'] else 'visible'}</b>",
        f"Network: <b>{esc(mode_text())}</b>",
        f"Pool: <b>{esc(proxy_diag())}</b>",
        f"Require proxy: <b>{'ON' if CONFIG.get('require_proxy') else 'OFF'}</b>",
        f"US region spoof: <b>{'ON' if CONFIG.get('force_us_region') else 'OFF'}</b>",
        f"Rotation: <b>{esc(CONFIG.get('rotation', 'session'))}</b>",
    ]
    if sess:
        ident = sess.identity or {}
        proxy = sess.proxy.display() if sess.proxy else "direct (no proxy used)"
        lines += [
            "━━━━━━━━━━━━━━━━━━━━",
            f"Stage: <b>{sess.stage.name}</b>",
            f"Proxy: <code>{esc(proxy)}</code>",
            f"Name: {esc(ident.get('full_name', '—'))}",
            f"Email: {esc(ident.get('email', '—'))}",
        ]
    else:
        lines.append("No active session for you.")
    return "\n".join(lines)


async def edit_or_send(q, text: str, kb: InlineKeyboardMarkup):
    try:
        await q.edit_message_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        try:
            await q.message.reply_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass


class Progress:
    def __init__(self, message):
        self.message = message
        self.lines: List[str] = []
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def __call__(self, text: str):
        async with self._lock:
            self.lines.append(text)
            self.lines = self.lines[-14:]
            now = time.time()
            if now - self._last < 0.7:
                return
            self._last = now
            body = "\n".join(f"• {esc(l)}" for l in self.lines)
            try:
                await self.message.edit_text(
                    "⏳ <b>Working…</b>\n" + body,
                    parse_mode="HTML",
                )
            except Exception:
                pass


async def do_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    await close_session(update.effective_user.id)
    await update.message.reply_text(main_text(), reply_markup=kb_main(), parse_mode="HTML")


async def do_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(help_text(), reply_markup=kb_back(), parse_mode="HTML")


async def do_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        status_text(update.effective_user.id), reply_markup=kb_back(), parse_mode="HTML"
    )


async def do_proxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(proxy_text(), reply_markup=kb_proxy(), parse_mode="HTML")


async def do_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    await close_session(update.effective_user.id)
    await update.message.reply_text("🛑 Session closed.", reply_markup=kb_main())


async def do_dump(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sess = sessions.get(update.effective_user.id)
    if not sess or not sess.page:
        await update.message.reply_text("No active page.", reply_markup=kb_main())
        return
    try:
        text = await inventory_text(sess.page)
    except Exception as e:
        text = f"dump failed: {type(e).__name__}: {e}"
    for i in range(0, len(text), 3800):
        try:
            await update.message.reply_text(text[i:i + 3800])
        except Exception:
            break


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    data = q.data or ""
    uid = q.from_user.id

    if data == "menu:home":
        context.user_data.pop("awaiting", None)
        await edit_or_send(q, main_text(), kb_main())
        return
    if data == "menu:new":
        context.user_data["awaiting"] = "url"
        await edit_or_send(
            q,
            "🚀 <b>New checkout</b>\n━━━━━━━━━━━━━━━━━━━━\nSend the Creem checkout URL.",
            kb_back(),
        )
        return
    if data == "menu:status":
        await edit_or_send(q, status_text(uid), kb_back())
        return
    if data == "menu:proxy":
        await edit_or_send(q, proxy_text(), kb_proxy())
        return
    if data == "menu:settings":
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "menu:help":
        await edit_or_send(q, help_text(), kb_back())
        return
    if data == "menu:cancel":
        context.user_data.pop("awaiting", None)
        await close_session(uid)
        await edit_or_send(q, main_text(), kb_main())
        return

    if data == "proxy:list":
        await edit_or_send(q, proxy_text(), kb_proxy())
        return
    if data == "proxy:add":
        context.user_data["awaiting"] = "proxy_bulk"
        await edit_or_send(
            q,
            "📥 <b>Add proxies</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send one per line, or upload a .txt file.\n\n"
            "<code>1.2.3.4:8000</code>\n"
            "<code>1.2.3.4:8000:user:pass</code>\n"
            "<code>socks5://user:pass@1.2.3.4:1080</code>",
            kb_back(),
        )
        return
    if data == "proxy:webshare":
        context.user_data["awaiting"] = "webshare"
        await edit_or_send(
            q,
            "🔑 <b>Webshare import</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Send your Webshare API token.\n"
            "It is used once to pull the proxy list and not stored.",
            kb_back(),
        )
        return
    if data == "proxy:test":
        await edit_or_send(q, "🔌 Testing all proxies…", kb_proxy())
        res = await proxy_pool.test_all()
        await edit_or_send(
            q,
            f"✅ Test done: <b>{res['ok']}/{res['total']}</b> reachable.\n\n" + proxy_text(),
            kb_proxy(),
        )
        return
    if data == "proxy:geo":
        await edit_or_send(q, "🌍 Geo-checking proxies (browser test)…", kb_proxy())
        res = await proxy_pool.test_geo()
        await edit_or_send(
            q,
            f"🌍 Geo done: <b>{res['matched']}</b> prefer "
            f"<b>{esc(CONFIG.get('prefer_country') or 'any')}</b> · "
            f"<b>{res['ok']}</b> reachable of <b>{res['total']}</b>.\n"
            "All countries are usable; preferred ones are picked first.\n\n"
            + proxy_text(),
            kb_proxy(),
        )
        return
    if data == "proxy:clear":
        n = proxy_pool.remove_dead()
        await edit_or_send(
            q, f"🧹 Removed <b>{n}</b> dead proxies.\n\n" + proxy_text(), kb_proxy()
        )
        return
    if data == "proxy:wipe":
        n = proxy_pool.clear()
        await edit_or_send(
            q, f"🗑 Wiped <b>{n}</b> proxies.\n\n" + proxy_text(), kb_proxy()
        )
        return

    if data == "cfg:proxy":
        CONFIG["use_proxy"] = not CONFIG["use_proxy"]
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:headless":
        CONFIG["headless"] = not CONFIG["headless"]
        await restart_browser()
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:autotest":
        CONFIG["autotest"] = not CONFIG["autotest"]
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:geo":
        CONFIG["strict_geo"] = not CONFIG["strict_geo"]
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:region":
        CONFIG["force_us_region"] = not CONFIG.get("force_us_region", True)
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:require":
        CONFIG["require_proxy"] = not CONFIG.get("require_proxy", True)
        await edit_or_send(q, settings_text(), kb_settings())
        return
    if data == "cfg:rotation":
        modes = ["session", "on_fail", "every_n", "off"]
        cur = CONFIG.get("rotation", "session")
        CONFIG["rotation"] = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "session"
        await edit_or_send(q, settings_text(), kb_settings())
        return


async def restart_browser():
    global main_browser
    if main_browser:
        try:
            await main_browser.close()
        except Exception:
            pass
    main_browser = None


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    awaiting = context.user_data.get("awaiting")
    if awaiting == "proxy_bulk":
        return await receive_bulk_proxies(update, context)
    if awaiting == "webshare":
        return await receive_webshare_key(update, context)
    if awaiting == "url":
        return await receive_url(update, context)
    if awaiting == "card":
        return await receive_card(update, context)
    sess = sessions.get(update.effective_user.id)
    if sess and sess.stage == Stage.PAYMENT and sess.page:
        return await receive_card(update, context)
    await update.message.reply_text(main_text(), reply_markup=kb_main(), parse_mode="HTML")


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("awaiting") != "proxy_bulk":
        return
    doc = update.message.document
    if not doc:
        return
    try:
        tg_file = await doc.get_file()
        data = await tg_file.download_as_bytearray()
        text = bytes(data).decode("utf-8", "ignore")
    except Exception as e:
        await update.message.reply_text(f"❌ File read failed: {esc(e)}", parse_mode="HTML")
        return
    context.user_data.pop("awaiting", None)
    added, skipped = proxy_pool.add_text(text)
    await update.message.reply_text(
        f"📥 Added <b>{added}</b>, skipped <b>{skipped}</b>. "
        f"Total <b>{len(proxy_pool.proxies)}</b>.",
        reply_markup=kb_proxy(), parse_mode="HTML",
    )


async def receive_bulk_proxies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    added, skipped = proxy_pool.add_text(update.message.text or "")
    if added and CONFIG["autotest"]:
        await update.message.reply_text(
            f"📥 Added <b>{added}</b>, skipped <b>{skipped}</b>. Testing exit geo…",
            reply_markup=kb_proxy(), parse_mode="HTML",
        )
        await proxy_pool.test_geo()
    await update.message.reply_text(
        f"📥 Added <b>{added}</b>, skipped <b>{skipped}</b>. "
        f"Total <b>{len(proxy_pool.proxies)}</b>.",
        reply_markup=kb_proxy(), parse_mode="HTML",
    )


async def receive_webshare_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    key = (update.message.text or "").strip()
    try:
        await update.message.delete()
    except Exception:
        pass
    msg = await update.message.reply_text("🔑 Fetching Webshare proxies…")
    try:
        fetched = await webshare_fetch(key)
        added = 0
        for p in fetched:
            if not any(x.key == p.key for x in proxy_pool.proxies):
                proxy_pool.proxies.append(p)
                added += 1
        if added:
            proxy_pool.save()
        await msg.edit_text(
            f"✅ Webshare: <b>{len(fetched)}</b> fetched, <b>{added}</b> new.\n"
            f"Total <b>{len(proxy_pool.proxies)}</b>.",
            reply_markup=kb_proxy(), parse_mode="HTML",
        )
        if added and CONFIG["autotest"]:
            await proxy_pool.test_geo()
    except Exception as e:
        await msg.edit_text(
            f"❌ Webshare fetch failed: <code>{esc(e)}</code>",
            reply_markup=kb_proxy(), parse_mode="HTML",
        )


async def receive_url(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    url = (update.message.text or "").strip()
    if not is_valid_creem_url(url):
        context.user_data["awaiting"] = "url"
        await update.message.reply_text(
            "❌ Invalid Creem URL. Link must be http(s) and contain creem.",
            reply_markup=kb_cancel(),
        )
        return
    uid = update.effective_user.id
    sess = await get_or_create_session(uid, update.effective_chat.id)
    sess.url = url
    msg = await update.message.reply_text("⏳ <b>Starting checkout…</b>", parse_mode="HTML")
    progress = Progress(msg)
    result = await run_us_checkout(sess, url, progress)
    if result != "ok":
        await msg.edit_text(
            f"❌ <b>Checkout failed</b>\n<code>{esc(result)}</code>",
            reply_markup=kb_main(), parse_mode="HTML",
        )
        await close_session(uid)
        return
    context.user_data["awaiting"] = "card"
    ident = sess.identity or {}
    proxy = sess.proxy.display() if sess.proxy else "direct"
    await msg.edit_text(
        "💳 <b>Payment page reached</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Identity: {esc(ident.get('full_name', '—'))}\n"
        f"Email: {esc(ident.get('email', '—'))}\n"
        f"Proxy: <code>{esc(proxy)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send the card:\n"
        "<code>4008950053572798|11|2029|650</code>\n"
        "<code>4111111111111111 12/28 123</code>",
        reply_markup=kb_cancel(), parse_mode="HTML",
    )


VERDICT_META = {
    "success": ("✅", "SUCCESS"),
    "declined": ("❌", "DECLINED"),
    "3ds": ("🔐", "3DS / OTP REQUIRED"),
    "error": ("⚠️", "ERROR"),
    "not_submitted": ("➖", "NOT SUBMITTED"),
    "unknown": ("❔", "UNKNOWN"),
}


async def receive_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting", None)
    text = (update.message.text or "").strip()
    uid = update.effective_user.id
    sess = sessions.get(uid)
    if not sess or not sess.page:
        await update.message.reply_text("Session expired. /start", reply_markup=kb_main())
        return
    parsed = parse_card_message(text)
    if not parsed:
        context.user_data["awaiting"] = "card"
        await update.message.reply_text(
            "❌ Card parse nahi hua.\n"
            "Send: <code>number|MM|YYYY|CVV</code> or <code>number MM/YY CVV</code>",
            reply_markup=kb_cancel(), parse_mode="HTML",
        )
        return

    sess.card_number = parsed["number"]
    sess.card_exp = parsed["exp"]
    sess.card_cvv = parsed["cvv"]
    sess.cardholder = (sess.identity or {}).get("full_name") or random_cardholder()
    sess.touch()
    try:
        await update.message.delete()
    except Exception:
        pass

    msg = await update.message.reply_text("💳 Filling card…")
    report = await fill_card_and_pay(
        sess.page, sess.card_number, sess.card_exp, sess.card_cvv, sess.cardholder
    )
    card_digits = digits(sess.card_number)
    sess.wipe_card()

    verdict = report.get("verdict", "unknown")
    icon, label = VERDICT_META.get(verdict, ("❔", "UNKNOWN"))
    fields = (
        f"num {'✓' if report.get('number') else '✗'} · "
        f"exp {'✓' if report.get('exp') else '✗'} · "
        f"cvv {'✓' if report.get('cvv') else '✗'} · "
        f"name {'✓' if report.get('holder') else '✗'}"
    )
    lines = [
        f"{icon} <b>PAYMENT RESULT</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Verdict: <b>{label}</b>",
        f"Card: <code>{esc(mask_card(card_digits))}</code>  exp {esc(parsed['exp'])}",
        f"Holder: {esc(sess.cardholder or '—')}",
        f"Fields: {fields}",
        f"Pay clicked: {'yes' if report.get('pay_clicked') else 'no'}",
    ]
    detail = report.get("detail") or ""
    if detail:
        lines.append(f"Detail: <code>{esc(detail[:280])}</code>")
    if verdict == "3ds":
        lines.append("")
        lines.append("🔐 Complete the OTP/3DS step in the browser, then check the page.")
    elif verdict == "success":
        lines.append("")
        lines.append("✅ Payment went through. Browser left open for your review.")
    elif verdict in ("declined", "error"):
        lines.append("")
        lines.append("Send another card to retry, or /cancel to close.")
    lines.append("")
    lines.append("Card data wiped from memory.")

    retry = verdict in ("declined", "error", "unknown", "not_submitted") or not (
        report.get("number") and report.get("exp") and report.get("cvv")
    )
    if retry:
        context.user_data["awaiting"] = "card"
        await msg.edit_text(
            "\n".join(lines), reply_markup=kb_cancel(), parse_mode="HTML"
        )
    else:
        await msg.edit_text("\n".join(lines), reply_markup=kb_main(), parse_mode="HTML")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception: %s", context.error)
    logger.error(traceback.format_exc())
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("Error. /start to reset.")
        except Exception:
            pass


async def cleanup_job(context: ContextTypes.DEFAULT_TYPE):
    expired = [uid for uid, s in list(sessions.items()) if s.is_expired()]
    for uid in expired:
        await close_session(uid)


async def post_init(application: Application):
    proxy_pool.load()

    # Hosting-friendly auto import: set WEBSHARE_TOKEN and the bot pulls the
    # proxy list on every boot (so a restart never comes back as "direct").
    token = (os.environ.get("WEBSHARE_TOKEN") or "").strip()
    if token:
        try:
            fetched = await webshare_fetch(token)
            added = 0
            for p in fetched:
                if not any(x.key == p.key for x in proxy_pool.proxies):
                    proxy_pool.proxies.append(p)
                    added += 1
            if added:
                proxy_pool.save()
                logger.info("Webshare env import: %d new proxies", added)
        except Exception as e:
            logger.warning("Webshare env import failed: %s", e)

    logger.info("Proxy pool: %d total, %d healthy", len(proxy_pool.proxies), len(proxy_pool.healthy()))
    try:
        await ensure_browser()
        logger.info("Chromium ready")
    except Exception as e:
        logger.error("Browser failed: %s — run: playwright install chromium", e)
    if CONFIG["autotest"] and proxy_pool.proxies:
        asyncio.create_task(proxy_pool.test_geo())
    try:
        if application.job_queue:
            application.job_queue.run_repeating(cleanup_job, interval=120, first=60)
        else:
            logger.warning("job_queue not available — install python-telegram-bot[job-queue]")
    except Exception as e:
        logger.warning("cleanup job not started: %s", e)


async def post_shutdown(application: Application):
    for uid in list(sessions.keys()):
        await close_session(uid)
    if main_browser:
        try:
            await main_browser.close()
        except Exception:
            pass
    if playwright_instance:
        try:
            await playwright_instance.stop()
        except Exception:
            pass


def main():
    if not BOT_TOKEN or len(BOT_TOKEN) < 30:
        print("ERROR: Bad TELEGRAM_BOT_TOKEN")
        sys.exit(1)
    print("Starting Creem Checkout Bot (GUI + proxy pool)…")
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", do_start))
    app.add_handler(CommandHandler("help", do_help))
    app.add_handler(CommandHandler("status", do_status))
    app.add_handler(CommandHandler("proxy", do_proxy))
    app.add_handler(CommandHandler("dump", do_dump))
    app.add_handler(CommandHandler("cancel", do_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(error_handler)
    logger.info("Polling…")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    if sys.platform.startswith("win"):
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
        except Exception:
            pass
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped by user")
    except Exception:
        print("=" * 60)
        print("FATAL CRASH:")
        traceback.print_exc()
        print("=" * 60)
        print("\nCommon fixes:")
        print("  1. pip install python-telegram-bot[job-queue]==21.6")
        print("  2. pip install playwright==1.48.0 faker")
        print("  3. playwright install chromium")
        print("  4. Make sure Python 3.10+ is used")
        print("  5. Run inside venv:  python -m venv venv && venv\\Scripts\\activate")
        sys.exit(1)
