"""
arena_account_manager.py — Arena AI account creation, persistence, and rotation.

Each Arena account can generate ~1 video per 24 hours. This module:
  1. Creates new accounts on-demand using temp mail (mail.tm)
  2. Persists account cookies to credentials/arena_accounts.json
  3. Tracks per-account cooldowns (24 h) and rotates to available accounts
  4. Reuses accounts whose cooldown has expired

Arena.ai registration flow (as of March 2026):
  1. Navigate to arena.ai → Click "Login" button → Opens modal
  2. Fill email in input[type="email"] → Click "Continue with email"
  3. Form shows "Create Account" with email pre-filled + optional name
  4. Click "Create Account" → Shows "Verify your email" message
  5. Email from team@everify.arena.ai with verification link
  6. Navigate to verification link → Redirects to /auth/set-password
  7. Fill password + confirm password → Click "Finish" → Logged in
"""

import json
import logging
import os
import random
import re
import signal
import string
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import requests

try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

ARENA_URL = "https://arena.ai"
ARENA_VIDEO_PATH = "/video"
ARENA_AUTH_COOKIE = "arena-auth-prod-v1"
ARENA_AUTH_COOKIES = {"arena-auth-prod-v1", "arena-auth-prod-v1-code-verifier"}
ARENA_AUX_COOKIES = {"cf_clearance", "__cf_bm", "user_country_code"}
ARENA_SAVE_COOKIES = ARENA_AUTH_COOKIES | ARENA_AUX_COOKIES

MAIL_TM_BASE = "https://api.mail.tm"
EMAILFAKE_URL = "https://emailfake.com"


class ArenaRateLimitError(Exception):
    """Raised when Arena shows a rate-limit message during account creation."""

# Default cooldown: 24 hours (each account gets 1 video per day)
DEFAULT_COOLDOWN = 86400


# ── Chrome helper functions ──────────────────────────────────────────────────

def _kill_cdp_port(port: int):
    try:
        r = subprocess.run(
            ["lsof", "-ti", f":{port}"],
            capture_output=True, text=True, timeout=5,
        )
        for pid in r.stdout.strip().split("\n"):
            pid = pid.strip()
            if pid and pid.isdigit():
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
        if r.stdout.strip():
            time.sleep(2)
    except Exception:
        pass


def _remove_locks(profile_dir):
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = Path(profile_dir) / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass


# ── Temp-mail helpers (multi-provider with fallback) ─────────────────────────


@dataclass
class TempInbox:
    address: str
    password: str
    token: str
    provider: str = ""


class _MailTMProvider:
    """mail.tm — REST-based temp mail."""

    def __init__(self):
        self._s = requests.Session()
        self._s.headers.update({"Accept": "application/json"})

    def _req(self, method, path, token="", **kw):
        hdrs = kw.pop("headers", {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        resp = self._s.request(
            method, f"{MAIL_TM_BASE}{path}", headers=hdrs, timeout=30, **kw,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"mail.tm {method}{path} -> {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.text else {}

    def _parse_list(self, data):
        if isinstance(data, list): return data
        if isinstance(data, dict): return data.get("hydra:member", [])
        return []

    def create_inbox(self) -> TempInbox:
        domains = self._parse_list(self._req("GET", "/domains?page=1"))
        if not domains:
            raise RuntimeError("mail.tm: no domains available")
        domain = domains[0]["domain"] if isinstance(domains[0], dict) else str(domains[0])
        local = "arena" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        address = f"{local}@{domain}"
        password = "Ar_" + "".join(random.choices(string.ascii_letters + string.digits, k=14))
        self._req("POST", "/accounts", json={"address": address, "password": password})
        tok = self._req("POST", "/token", json={"address": address, "password": password}).get("token", "")
        if not tok:
            raise RuntimeError("mail.tm: failed to get auth token")
        logger.info("mail.tm inbox created: %s", address)
        return TempInbox(address=address, password=password, token=tok, provider="mail.tm")

    def get_messages(self, inbox: TempInbox) -> list:
        return self._parse_list(self._req("GET", "/messages?page=1", token=inbox.token))

    def get_message(self, inbox: TempInbox, msg_id: str) -> dict:
        return self._req("GET", f"/messages/{msg_id}", token=inbox.token)

    def close(self): pass


class _EmailFakeProvider:
    """emailfake.com — scrape-based temp mail using curl_cffi for Cloudflare bypass.

    Creates inboxes on various domains (nemobaby.store, etc.) and polls
    the inbox page HTML for incoming messages.
    """

    def __init__(self):
        try:
            from curl_cffi import requests as curl_requests
            self._s = curl_requests.Session(impersonate="chrome")
        except ImportError:
            raise RuntimeError("emailfake requires curl_cffi: pip install curl_cffi")
        self._inbox_url = ""

    def create_inbox(self) -> TempInbox:
        r = self._s.get(EMAILFAKE_URL + "/", timeout=20)
        if r.status_code != 200:
            raise RuntimeError(f"emailfake: status {r.status_code}")
        m = re.search(r'id="email_ch_text"[^>]*>([^<]+@[^<]+)<', r.text)
        if not m:
            m = re.search(r'class="[^"]*emailtxt[^"]*"[^>]*>([^<]+@[^<]+)', r.text)
        if not m:
            m = re.search(r'"email"\s*:\s*"([^"]+@[^"]+)"', r.text)
        if not m:
            raise RuntimeError("emailfake: could not extract email from page")
        email = m.group(1).strip()
        local, domain = email.split("@", 1)
        self._inbox_url = f"{EMAILFAKE_URL}/{domain}/{local}"
        # Visit inbox page to establish session cookie
        self._s.get(self._inbox_url, timeout=20)
        logger.info("emailfake inbox created: %s", email)
        return TempInbox(
            address=email, password="", token=f"{domain}/{local}",
            provider="emailfake",
        )

    def get_messages(self, inbox: TempInbox) -> list:
        """Poll the inbox page and parse any received emails from HTML."""
        inbox_url = f"{EMAILFAKE_URL}/{inbox.token}"
        try:
            r = self._s.get(inbox_url, timeout=20)
        except Exception as e:
            logger.debug("emailfake poll error: %s", e)
            return []
        if r.status_code != 200:
            return []

        messages = []
        # emailfake shows messages inline in the inbox page HTML
        # Look for email content blocks (letter/message divs)
        # The page reloads when mail arrives, showing content directly
        html = r.text

        # Extract individual message blocks
        # emailfake uses class="e7m letterslist" for message list items
        msg_blocks = re.findall(
            r'<div[^>]*class="[^"]*(?:letterslist|e_body|mail_body)[^"]*"[^>]*>(.*?)</div>',
            html, re.DOTALL | re.IGNORECASE,
        )

        # Also check for full email body display (shown when only 1 message)
        body_match = re.search(
            r'<div[^>]*id="(?:email-body|e_body|fullmessage)"[^>]*>(.*?)</div>',
            html, re.DOTALL | re.IGNORECASE,
        )

        # Extract subject lines
        subjects = re.findall(
            r'<(?:span|div|td)[^>]*class="[^"]*(?:subj|subject)[^"]*"[^>]*>(.*?)</(?:span|div|td)>',
            html, re.DOTALL | re.IGNORECASE,
        )

        # Extract from addresses
        froms = re.findall(
            r'<(?:span|div|td)[^>]*class="[^"]*(?:from|sender)[^"]*"[^>]*>(.*?)</(?:span|div|td)>',
            html, re.DOTALL | re.IGNORECASE,
        )

        if msg_blocks or body_match or subjects:
            body_html = ""
            if body_match:
                body_html = body_match.group(1)
            elif msg_blocks:
                body_html = msg_blocks[0]

            subject = subjects[0].strip() if subjects else ""
            from_addr = froms[0].strip() if froms else ""

            # Clean HTML tags for plain text
            clean = re.sub(r'<[^>]+>', ' ', body_html).strip()
            clean = re.sub(r'\s+', ' ', clean)

            if clean or subject:
                messages.append({
                    "id": "1",
                    "subject": subject,
                    "from": from_addr,
                    "html": body_html,
                    "text": clean,
                })

        # Also scan entire page for Arena verification links
        if not messages:
            arena_link = re.search(
                r'https://arena\.ai/[^\s"\'<>\]]{20,}', html,
            )
            if arena_link:
                messages.append({
                    "id": "1",
                    "subject": "Arena Verification",
                    "html": html,
                    "text": arena_link.group(0),
                })

        return messages

    def get_message(self, inbox: TempInbox, msg_id: str) -> dict:
        msgs = self.get_messages(inbox)
        return msgs[0] if msgs else {}

    def close(self): pass


class TempMailClient:
    """Multi-provider temp mail client with automatic fallback.

    Tries providers in order until one works:
    1. emailfake.com (curl_cffi, many domains)
    2. mail.tm (REST API — fallback)
    """

    def __init__(self):
        self._active_provider = None
        self._active_name = ""

    def create_inbox(self) -> TempInbox:
        errors = []

        # Try emailfake first (curl_cffi, many domains)
        # Then fall back to mail.tm (REST API)
        providers = [
            ("emailfake", _EmailFakeProvider),
            ("mail.tm", _MailTMProvider),
        ]

        for name, cls in providers:
            try:
                provider = cls()
                inbox = provider.create_inbox()
                self._active_provider = provider
                self._active_name = name
                return inbox
            except Exception as e:
                errors.append(f"{name}: {e}")
                logger.debug("%s failed: %s", name, e)

        raise RuntimeError(f"All temp mail providers failed: {'; '.join(errors)}")

    def wait_for_message(
        self, inbox: TempInbox, timeout_s: int = 240, poll_s: int = 5,
    ) -> Optional[dict]:
        if not self._active_provider:
            return None

        # Standard polling via get_messages/get_message for all providers
        deadline = time.time() + timeout_s
        seen: set = set()
        while time.time() < deadline:
            try:
                msgs = self._active_provider.get_messages(inbox)
                for msg in (msgs if isinstance(msgs, list) else []):
                    mid = str(msg.get("id", msg.get("mail_id", "")))
                    if mid in seen or not mid: continue
                    seen.add(mid)
                    full = self._active_provider.get_message(inbox, mid)
                    if not full or not isinstance(full, dict):
                        full = msg
                    full = self._normalise_message(full)
                    logger.info("New message: subject=%r", full.get("subject", ""))
                    return full
            except Exception as e:
                logger.debug("Poll error: %s", e)
            time.sleep(poll_s)
        return None

    def cleanup(self):
        if hasattr(self._active_provider, "close"):
            try: self._active_provider.close()
            except Exception: pass

    @staticmethod
    def _normalise_message(msg: dict) -> dict:
        result = dict(msg)
        for src, dst in [("mail_body", "html"), ("mail_subject", "subject"),
                          ("body", "html"), ("content", "html"),
                          ("html_body", "html"), ("text_body", "text"),
                          ("title", "subject"), ("headerSubject", "subject"),
                          ("mail_html", "html"), ("mail_text", "text"),
                          ("from", "from"), ("fromAddr", "from")]:
            if src in msg and dst not in result:
                result[dst] = msg[src]
        return result

    def extract_verification_link(self, message: dict) -> Optional[str]:
        """Extract the Arena verification link from email body."""
        body = " ".join(
            str(message.get(k, ""))
            for k in ("subject", "intro", "text", "html")
        )
        for pattern in [
            r'https://arena\.ai/nextjs-api/callback/email\?[^\s"\'<>\]]+',
            r'https://arena\.ai/[^\s"\'<>\]]+verify[^\s"\'<>\]]*',
            r'https://arena\.ai/[^\s"\'<>\]]+confirm[^\s"\'<>\]]*',
            r'https://arena\.ai/[^\s"\'<>\]]+auth[^\s"\'<>\]]*',
            r'https://arena\.ai/[^\s"\'<>\]]+token[^\s"\'<>\]]*',
            r'https://[^\s"\'<>\]]*arena[^\s"\'<>\]]*/[^\s"\'<>\]]*token[^\s"\'<>\]]*',
        ]:
            m = re.search(pattern, body, re.IGNORECASE)
            if m:
                url = m.group(0).rstrip(".,;)")
                logger.info("Found verification link: %s", url[:120])
                return url
        m = re.search(r'https://arena\.ai/[^\s"\'<>\]]{20,}', body)
        if m:
            url = m.group(0).rstrip(".,;)")
            logger.info("Fallback verification link: %s", url[:120])
            return url
        return None

    def extract_otp_code(self, message: dict) -> Optional[str]:
        body = " ".join(
            str(message.get(k, "")) for k in ("subject", "intro", "text", "html")
        )
        m = re.search(r"\b(\d{6})\b", body)
        return m.group(1) if m else None


# ── Browser-page helpers ─────────────────────────────────────────────────────


def wait_for_cloudflare(page, timeout: int = 30):
    try:
        body = (page.inner_text("body") or "")[:800].lower()
    except Exception:
        return
    if "challenge" not in body and "cloudflare" not in body:
        return
    logger.info("Cloudflare challenge detected — waiting up to %ds...", timeout)
    for _ in range(timeout):
        time.sleep(1)
        try:
            b = (page.inner_text("body") or "")[:500].lower()
            if "challenge" not in b and "cloudflare" not in b:
                logger.info("Cloudflare resolved")
                time.sleep(2)
                return
        except Exception:
            continue
    logger.warning("Cloudflare challenge not resolved after %ds", timeout)


def navigate_to_arena(page, path: str = ""):
    url = ARENA_URL.rstrip("/") + path
    logger.info("Navigating to %s", url)
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(3)
    wait_for_cloudflare(page)


def is_arena_logged_in(page) -> bool:
    """Check if we're logged into Arena. Logged-in users don't see the Login button in the header."""
    url = (page.url or "").lower()
    if any(k in url for k in ("/login", "/signin", "/auth/sign")):
        return False
    try:
        # If "Login" button is visible in the header, we're NOT logged in
        login_btn = page.evaluate("""() => {
            const buttons = [...document.querySelectorAll('button')];
            for (const btn of buttons) {
                const text = (btn.textContent||'').trim();
                const r = btn.getBoundingClientRect();
                if (text === 'Login' && r.width > 0 && r.height > 0) return true;
            }
            return false;
        }""")
        if login_btn:
            return False
    except Exception:
        pass
    # If no Login button visible, assume logged in
    return True


def _click_first(page, selectors: list[str]) -> bool:
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click()
                return True
        except Exception:
            continue
    return False


def _click_button_by_exact_text(page, text: str) -> bool:
    """Click a button by exact text content (not substring match)."""
    return page.evaluate("""(text) => {
        const buttons = [...document.querySelectorAll('button')];
        for (const btn of buttons) {
            const btnText = (btn.textContent||'').trim();
            const r = btn.getBoundingClientRect();
            if (btnText === text && r.width > 0 && r.height > 0 && !btn.disabled) {
                btn.click();
                return true;
            }
        }
        return false;
    }""", text)


def _accept_cookies(page):
    """Dismiss the cookie consent banner if present."""
    try:
        if _click_button_by_exact_text(page, "Accept Cookies"):
            logger.info("Accepted cookies banner")
            time.sleep(2)
    except Exception:
        pass


# ── Password generation ──────────────────────────────────────────────────────

def _generate_arena_password() -> str:
    """Generate a password meeting Arena requirements:
    8+ chars, 1 uppercase, 1 lowercase, 1 symbol."""
    upper = random.choice(string.ascii_uppercase)
    lower = random.choice(string.ascii_lowercase)
    symbol = random.choice("!@#$%&*")
    rest = "".join(random.choices(string.ascii_letters + string.digits, k=9))
    pw = upper + lower + symbol + rest
    # Shuffle so the required chars aren't always at the start
    pw_list = list(pw)
    random.shuffle(pw_list)
    return "".join(pw_list)


# ── Headless account creation (no browser) ───────────────────────────────────


def _parse_set_cookies_for_playwright(response) -> list[dict]:
    """Parse Set-Cookie headers from a curl_cffi response into Playwright
    cookie format suitable for ``context.add_cookies()``."""
    cookies = []
    for header in response.headers.get_list("set-cookie"):
        parts = header.split(";")
        if not parts:
            continue
        name_value = parts[0].strip()
        if "=" not in name_value:
            continue
        name, value = name_value.split("=", 1)
        cookie: dict = {
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".arena.ai",
            "path": "/",
            "httpOnly": False,
            "secure": False,
            "sameSite": "Lax",
        }
        for part in parts[1:]:
            part_stripped = part.strip()
            part_lower = part_stripped.lower()
            if part_lower.startswith("domain="):
                cookie["domain"] = part_stripped[7:]
            elif part_lower.startswith("path="):
                cookie["path"] = part_stripped[5:]
            elif part_lower == "httponly":
                cookie["httpOnly"] = True
            elif part_lower == "secure":
                cookie["secure"] = True
            elif part_lower.startswith("samesite="):
                cookie["sameSite"] = part_stripped[9:].capitalize()
            elif part_lower.startswith("expires="):
                try:
                    from email.utils import parsedate_to_datetime
                    dt = parsedate_to_datetime(part_stripped[8:])
                    cookie["expires"] = int(dt.timestamp())
                except Exception:
                    pass
            elif part_lower.startswith("max-age="):
                try:
                    cookie["expires"] = int(time.time()) + int(part_stripped[8:])
                except Exception:
                    pass
        cookies.append(cookie)
    return cookies


def _login_headless(email: str, password: str, proxy_url: str = "") -> list[dict]:
    """Login to Arena via API and return Playwright-format cookies.

    Uses ``POST /nextjs-api/sign-in/email`` with curl_cffi for Cloudflare bypass.
    Returns a list of cookie dicts ready for ``context.add_cookies()``.
    """
    if curl_requests is None:
        raise RuntimeError("curl_cffi is required for headless login")

    proxy = proxy_url or None
    s = curl_requests.Session(impersonate="chrome", proxy=proxy)

    # Visit homepage to get baseline cookies (cf, country etc.)
    s.get(ARENA_URL, timeout=20)

    # Login
    r = s.post(
        f"{ARENA_URL}/nextjs-api/sign-in/email",
        json={
            "email": email,
            "password": password,
            "shouldLinkHistory": False,
            "marketingConsent": False,
            "registeredCountryCode": "US",
        },
        headers={"Content-Type": "application/json"},
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Login failed: {r.status_code} {r.text[:200]}")

    resp = r.json()
    if not resp.get("success"):
        raise RuntimeError(f"Login rejected: {resp}")

    logger.info("Headless login success for %s", email)

    # Parse auth cookies from Set-Cookie headers
    cookies = _parse_set_cookies_for_playwright(r)

    # Filter to auth-relevant cookies only
    auth_names = {"arena-auth-prod-v1.0", "arena-auth-prod-v1.1",
                  "arena-auth-prod-v1-code-verifier"}
    auth_cookies = [c for c in cookies if c["name"] in auth_names]

    if not auth_cookies:
        logger.warning("No auth cookies in login response — returning all cookies")
        return cookies

    return auth_cookies


def _validate_account_cookies(cookies: list[dict], proxy_url: str = "") -> tuple[bool, str]:
    """Validate whether cookies map to a usable Arena app user.

    A successful auth cookie set must be able to load ``/api/me`` and return
    a concrete user object. Some sign-in responses can succeed while the app
    user record is missing ("User not found").
    """
    if curl_requests is None:
        return False, "curl_cffi unavailable"
    if not cookies:
        return False, "no cookies"

    proxy = proxy_url or None
    s = curl_requests.Session(impersonate="chrome", proxy=proxy)
    try:
        # Establish baseline and attach auth cookies.
        s.get(ARENA_URL, timeout=20)
        for c in cookies:
            s.cookies.set(
                c.get("name", ""),
                c.get("value", ""),
                domain=c.get("domain", ".arena.ai"),
                path=c.get("path", "/"),
            )

        r = s.get(f"{ARENA_URL}/api/me", timeout=20)
        if r.status_code != 200:
            body = (r.text or "")[:200]
            return False, f"/api/me {r.status_code}: {body}"

        data = r.json()
        user = data.get("user") if isinstance(data, dict) else None
        if not user or not user.get("id"):
            return False, "missing user.id in /api/me"

        return True, "ok"
    except Exception as e:
        return False, str(e)
    finally:
        try:
            s.close()
        except Exception:
            pass


def _create_account_headless(proxy_url: str = "") -> dict:
    """Create a new Arena account entirely via HTTP API (no browser).

    Flow:
      1. Create mail.tm inbox
      1b. Visit homepage → get provisional_user_id cookie
      1c. POST /nextjs-api/sign-up to create anonymous user in Arena DB
      2. POST /nextjs-api/sign-up/magic-link
      3. Wait for verification email
      4. GET magic link → redirect to /auth/set-password?token=...
      5. POST /nextjs-api/auth/set-password with {password, token}
      6. Extract auth cookies from session (set-password already authenticates)
      6b. If email already had an account, use password-reset flow instead

    Returns dict with keys: email, password, cookies (Playwright format).
    Raises RuntimeError on failure, ArenaRateLimitError on rate limit.
    """
    if curl_requests is None:
        raise RuntimeError("curl_cffi is required for headless account creation")

    from urllib.parse import urlparse, parse_qs

    proxy = proxy_url or None

    # 1. Create mail.tm inbox
    mail_provider = _MailTMProvider()
    inbox = mail_provider.create_inbox()
    logger.info("Headless signup: email=%s", inbox.address)

    # 1b. Visit homepage to get provisional_user_id cookie
    s = curl_requests.Session(impersonate="chrome", proxy=proxy)
    s.get(ARENA_URL, timeout=20)

    provisional_id = dict(s.cookies).get("provisional_user_id", "")
    if not provisional_id:
        logger.warning("No provisional_user_id cookie from homepage")

    # 1c. Create anonymous user in Arena's DB (required since ~March 2026)
    if provisional_id:
        r = s.post(
            f"{ARENA_URL}/nextjs-api/sign-up",
            json={
                "provisionalUserId": provisional_id,
                "recaptchaToken": "",
            },
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        if r.status_code == 200:
            logger.info("Anonymous user created (provisional=%s)", provisional_id[:12])
        elif r.status_code == 429:
            raise ArenaRateLimitError("Anonymous user creation rate limited")
        else:
            logger.warning(
                "Anonymous user creation returned %d: %s (continuing anyway)",
                r.status_code, (r.text or "")[:200],
            )

    # 2. Signup via magic link API
    r = s.post(
        f"{ARENA_URL}/nextjs-api/sign-up/magic-link",
        json={
            "email": inbox.address,
            "fullName": "Arena User",
            "shouldLinkHistory": True,
            "marketingConsent": False,
            "registeredCountryCode": "US",
        },
        headers={"Content-Type": "application/json"},
        timeout=20,
    )
    if r.status_code == 429 or "rate limit" in (r.text or "").lower():
        raise ArenaRateLimitError("Signup rate limited")
    if r.status_code != 200:
        raise RuntimeError(f"Signup failed: {r.status_code} {r.text[:300]}")

    resp = r.json()
    if not resp.get("success"):
        error_msg = resp.get("error", resp.get("message", str(resp)))
        if "rate limit" in str(error_msg).lower():
            raise ArenaRateLimitError(f"Signup rate limited: {error_msg}")
        raise RuntimeError(f"Signup rejected: {error_msg}")

    logger.info("Signup magic link sent to %s", inbox.address)

    # 3. Wait for verification email
    message = None
    deadline = time.time() + 120
    while time.time() < deadline:
        try:
            msgs = mail_provider.get_messages(inbox)
            for msg in (msgs if isinstance(msgs, list) else []):
                mid = str(msg.get("id", ""))
                if mid:
                    full = mail_provider.get_message(inbox, mid)
                    message = full
                    break
        except Exception as e:
            logger.debug("Email poll error: %s", e)
        if message:
            break
        time.sleep(5)

    if not message:
        raise RuntimeError(f"No verification email received for {inbox.address}")

    # 4. Extract magic link from email
    temp_client = TempMailClient()
    link = temp_client.extract_verification_link(message)
    if not link:
        raise RuntimeError("No verification link found in email")

    logger.info("Following magic link: %s", link[:120])
    r = s.get(link, timeout=30, allow_redirects=True)
    final_url = str(r.url or "")

    password = _generate_arena_password()

    # Check if this is a password-reset redirect (email already had an account)
    if "/auth/set-password" in final_url:
        # Normal new-account flow
        parsed = urlparse(final_url)
        token = parse_qs(parsed.query).get("token", [None])[0]
        if not token:
            raise RuntimeError(f"No token in set-password URL: {final_url[:200]}")

        r = s.post(
            f"{ARENA_URL}/nextjs-api/auth/set-password",
            json={"password": password, "token": token},
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Set password failed: {r.status_code} {r.text[:300]}")
        resp = r.json()
        if not resp.get("success"):
            raise RuntimeError(f"Set password rejected: {resp}")
        logger.info("Password set successfully for %s", inbox.address)

    elif "reset-password" in final_url or "auth=reset" in final_url:
        # Email already had an Arena account — handle password reset
        logger.info("Email already has account — handling password reset for %s", inbox.address)
        parsed = urlparse(final_url)
        code = parse_qs(parsed.query).get("code", [None])[0]
        if not code:
            raise RuntimeError(f"No code in reset-password URL: {final_url[:200]}")

        r = s.post(
            f"{ARENA_URL}/nextjs-api/reset-password/confirm",
            json={
                "password": password,
                "code": code,
                "shouldLinkHistory": True,
            },
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        if r.status_code != 200:
            raise RuntimeError(f"Password reset failed: {r.status_code} {r.text[:300]}")
        resp = r.json()
        if not resp.get("success"):
            raise RuntimeError(f"Password reset rejected: {resp}")
        logger.info("Password reset successfully for %s", inbox.address)

    else:
        raise RuntimeError(f"Magic link redirected to unexpected page: {final_url[:200]}")

    # 6. Extract auth cookies from the session (set-password already authenticates)
    cookies = _parse_set_cookies_for_playwright(r)
    auth_names = {"arena-auth-prod-v1.0", "arena-auth-prod-v1.1",
                  "arena-auth-prod-v1-code-verifier"}
    auth_cookies = [c for c in cookies if c["name"] in auth_names]

    if not auth_cookies:
        # Fallback: login separately to get cookies
        logger.info("No auth cookies from set-password response — logging in separately")
        auth_cookies = _login_headless(inbox.address, password, proxy_url)

    return {"email": inbox.address, "password": password, "cookies": auth_cookies}


def _set_password_after_verification(page, password: str) -> bool:
    """Fill the set-password form that Arena shows after email verification.
    
    Page: /auth/set-password?token=...
    Inputs: input[name='password'], input[name='confirmPassword']
    Button: 'Finish' (type=submit)
    """
    url = (page.url or "").lower()
    
    # Check if we're on the set-password page
    if "/auth/set-password" not in url and "set-password" not in url:
        # Not on the password page — maybe already logged in
        logger.info("Not on set-password page (URL: %s) — skipping password step", page.url[:100])
        return True
    
    logger.info("Password setup page detected — filling password form")
    
    # Wait for password inputs to render
    pw_input = None
    for _ in range(10):
        pw_input = page.query_selector('input[name="password"]')
        if pw_input and pw_input.is_visible():
            break
        pw_input = None
        time.sleep(1)
    
    if not pw_input:
        logger.error("Password input not found on set-password page")
        return False
    
    confirm_input = page.query_selector('input[name="confirmPassword"]')
    if not confirm_input or not confirm_input.is_visible():
        logger.error("Confirm password input not found")
        return False
    
    # Fill both password fields
    pw_input.fill(password)
    time.sleep(0.3)
    confirm_input.fill(password)
    time.sleep(0.5)
    logger.info("Filled password and confirm password fields")
    
    # Click "Finish" button
    if _click_button_by_exact_text(page, "Finish"):
        logger.info("Clicked 'Finish' — submitting password")
        time.sleep(5)
        return True
    
    # Fallback: submit button
    submit = page.query_selector('button[type="submit"]')
    if submit and submit.is_visible():
        submit.click()
        logger.info("Clicked submit button")
        time.sleep(5)
        return True
    
    logger.error("Could not find 'Finish' or submit button")
    return False


# ── Signup helpers (Arena.ai March 2026 flow) ───────────────────────────────


def _open_login_dialog(page) -> bool:
    """Click the Login button in the Arena header to open the auth dialog."""
    # Retry finding Login button — page may still be rendering after cookie accept.
    # The Login button can be hidden (0x0) while the cookie consent banner is
    # visible, so we also try dismissing cookies and reloading if needed.
    btn_texts = ["Login", "Log in", "Log In", "Sign in", "Sign In",
                  "Sign up", "Sign Up", "Get Started", "Get started"]
    found = False
    reloaded = False
    for wait_round in range(20):
        # After 5 failed attempts, try dismissing cookie banner and reloading
        if wait_round == 5 and not reloaded:
            _accept_cookies(page)
            time.sleep(1)
        if wait_round == 8 and not reloaded:
            logger.info("Login button not found — reloading page")
            reloaded = True
            try:
                page.reload(wait_until="domcontentloaded", timeout=30_000)
                time.sleep(3)
                _accept_cookies(page)
                time.sleep(2)
            except Exception as e:
                logger.debug("Reload failed: %s", e)

        for btn_text in btn_texts:
            if _click_button_by_exact_text(page, btn_text):
                logger.info("Opened login dialog via '%s' button", btn_text)
                found = True
                break
        if found:
            break
        # Fallback: try clicking any button/link with login-related text
        clicked = page.evaluate("""() => {
            const els = [...document.querySelectorAll('button, a')];
            for (const el of els) {
                const text = (el.textContent || '').trim().toLowerCase();
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0
                    && (text === 'login' || text === 'log in' || text === 'sign in'
                        || text === 'sign up' || text === 'get started')) {
                    el.click();
                    return text;
                }
            }
            const links = [...document.querySelectorAll('a[href*="login"], a[href*="signin"], a[href*="auth"]')];
            for (const link of links) {
                const r = link.getBoundingClientRect();
                if (r.width > 0 && r.height > 0) { link.click(); return 'link:' + link.href; }
            }
            return false;
        }""")
        if clicked:
            logger.info("Opened login dialog via fallback: %s", clicked)
            found = True
            break
        if wait_round < 19:
            time.sleep(1)

    if not found:
        logger.warning("Could not find Login button after 20 attempts")
        return False

    # Wait for dialog to fully render
    for _ in range(10):
        time.sleep(1)
        try:
            dialog = page.query_selector('[role="dialog"]')
            if dialog and dialog.is_visible():
                logger.info("Login dialog visible")
                time.sleep(1)
                return True
        except Exception:
            pass
    url = (page.url or "").lower()
    if "login" in url or "signin" in url or "auth" in url:
        logger.info("Navigated to login page instead of dialog")
        return True
    logger.warning("Dialog not detected after click, continuing anyway")
    return True


def _fill_email_and_continue(page, email: str) -> bool:
    """Fill the email field in the login dialog and click 'Continue with email'."""
    # Poll for email input (dialog may still be rendering)
    email_input = None
    for attempt in range(10):
        email_input = page.query_selector('input[type="email"]')
        if email_input and email_input.is_visible():
            break
        email_input = None
        time.sleep(1)
        if attempt == 0:
            logger.info("Waiting for email input to appear...")
    if not email_input:
        logger.error("No email input found in login dialog after 10s")
        return False
    email_input.fill(email)
    logger.info("Filled email: %s", email)
    time.sleep(0.5)

    # Click "Continue with email" (exact text match to avoid "Continue with Google")
    if _click_button_by_exact_text(page, "Continue with email"):
        logger.info("Clicked 'Continue with email'")
        time.sleep(3)
        return True

    logger.error("Could not find 'Continue with email' button")
    return False


def _fill_create_account_form(page, email: str, password: str, name: str = "User"):
    """Fill the Create Account form and submit it.

    After 'Continue with email', Arena shows either:
    - Create Account form (new email): email, name, password + submit
    - Login form (existing email): password, 'Login', 'Forgot your password?'

    Returns True on success, False on error, or 'login_form' if email exists.
    """
    # Poll for definitive form state
    form_state = None
    for poll in range(6):
        form_state = page.evaluate("""() => {
            const body = document.body.innerText || '';
            const dialog = document.querySelector('[role="dialog"]');
            const dialogText = dialog ? dialog.innerText : body;
            const inputs = [...document.querySelectorAll('input')].filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            }).map(el => ({type: el.type, name: el.name, placeholder: el.placeholder}));
            const allButtons = [...document.querySelectorAll('button')].map(el => ({
                text: (el.textContent||'').trim(),
                disabled: el.disabled,
                visible: el.getBoundingClientRect().width > 0,
            }));
            return {
                hasCreateAccount: allButtons.some(b => /create account/i.test(b.text)),
                hasSignUp: allButtons.some(b => /sign up/i.test(b.text)),
                hasPasswordField: inputs.some(i => i.type === 'password'),
                hasNameField: inputs.some(i => i.name === 'fullName' || i.name === 'name'),
                hasForgotPassword: dialogText.includes('Forgot your password'),
                isLoginForm: dialogText.includes('Login to your account'),
                hasUpdateCheckbox: dialogText.includes('Send me product updates'),
                allButtons: allButtons,
                inputs: inputs,
            };
        }""")
        if (form_state.get("hasCreateAccount") or form_state.get("hasSignUp")
                or form_state.get("isLoginForm") or form_state.get("hasUpdateCheckbox")
                or form_state.get("hasForgotPassword")):
            break
        time.sleep(2)

    logger.info("Form state: updateCheckbox=%s, loginForm=%s, forgotPw=%s",
                form_state.get("hasUpdateCheckbox"),
                form_state.get("isLoginForm"),
                form_state.get("hasForgotPassword"))

    # Check for rate limit / error messages in dialog
    try:
        dialog_text = page.evaluate("""() => {
            const dialog = document.querySelector('[role="dialog"]');
            return dialog ? dialog.innerText : '';
        }""")
        if dialog_text and ("rate limit" in dialog_text.lower()
                            or "try again later" in dialog_text.lower()
                            or "failed to get email" in dialog_text.lower()):
            logger.warning("Arena rate limit detected: %s", dialog_text[:200])
            return "rate_limit"
    except Exception:
        pass

    # Case 1: Login form — email already exists on Arena
    if form_state.get("isLoginForm") or (
        form_state.get("hasForgotPassword")
        and not form_state.get("hasUpdateCheckbox")
        and not form_state.get("hasCreateAccount")
        and not form_state.get("hasSignUp")
    ):
        logger.warning("Arena shows Login form — email %s already exists", email)
        return "login_form"

    # Case 2: Create Account form
    if form_state.get("hasUpdateCheckbox") or form_state.get("hasCreateAccount") or form_state.get("hasSignUp"):
        # Fill email if empty
        email_field = page.query_selector('input[name="email"], input[type="email"]')
        if email_field and email_field.is_visible():
            val = email_field.evaluate("el => el.value")
            if not val:
                email_field.fill(email)

        # Fill name
        for name_sel in ['input[name="fullName"]', 'input[name="name"]', 'input[placeholder*="name" i]']:
            name_field = page.query_selector(name_sel)
            if name_field and name_field.is_visible():
                name_field.fill(name)
                break

        # Fill password (required for submit button to enable)
        pw_fields = page.query_selector_all('input[type="password"]')
        visible_pw = [f for f in pw_fields if f.is_visible()]
        if visible_pw:
            visible_pw[0].fill(password)
            logger.info("Filled password in create account form")
            if len(visible_pw) >= 2:
                visible_pw[1].fill(password)
        time.sleep(1)

        # Click submit
        for btn_text in ["Create Account", "Create account", "Sign up", "Sign Up", "Register", "Submit"]:
            if _click_button_by_exact_text(page, btn_text):
                logger.info("Clicked '%s'", btn_text)
                time.sleep(5)
                return True

        # Fallback: any submit-like button in dialog
        submitted = page.evaluate("""() => {
            const dialog = document.querySelector('[role="dialog"]');
            if (!dialog) return false;
            const buttons = [...dialog.querySelectorAll('button')];
            for (const btn of buttons) {
                const text = (btn.textContent || '').trim().toLowerCase();
                if ((text.includes('create') || text.includes('sign') || text.includes('register'))
                    && !btn.disabled && btn.getBoundingClientRect().width > 0) {
                    btn.click(); return text;
                }
            }
            const submit = dialog.querySelector('button[type="submit"]');
            if (submit && !submit.disabled) { submit.click(); return 'submit'; }
            return false;
        }""")
        if submitted:
            logger.info("Clicked submit button: %s", submitted)
            time.sleep(5)
            return True

        logger.error("Could not find submit button")
        return False

    # Case 3: Neither form found
    logger.error("Could not identify form type. Inputs: %s", form_state.get("inputs", []))
    return False


def _submit_otp(page, code: str) -> bool:
    """Submit an OTP code if Arena changes to OTP-based verification."""
    try:
        otp_inputs = page.query_selector_all(
            'input[inputmode="numeric"], input[autocomplete="one-time-code"]'
        )
        if len(otp_inputs) >= 4:
            for i, ch in enumerate(code[: len(otp_inputs)]):
                otp_inputs[i].fill(ch)
            time.sleep(0.5)
            _click_first(page, [
                'button[type="submit"]',
                'button:has-text("Verify")',
                'button:has-text("Continue")',
            ])
            return True
    except Exception:
        pass
    for sel in [
        'input[name*="code" i]',
        'input[placeholder*="code" i]',
        'input[autocomplete="one-time-code"]',
        'input[type="text"]',
    ]:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(code)
                time.sleep(0.5)
                _click_first(page, [
                    'button[type="submit"]',
                    'button:has-text("Verify")',
                    'button:has-text("Continue")',
                ])
                return True
        except Exception:
            continue
    try:
        page.keyboard.press("Enter")
        return True
    except Exception:
        return False


# Keep old function names as aliases for backward compatibility with arena_flow.py
def _open_signup_form(page) -> bool:
    """Legacy alias — opens login dialog (Arena has no separate signup)."""
    return _open_login_dialog(page)


def _fill_email_field(page, email: str) -> bool:
    """Legacy alias — fills email and clicks 'Continue with email'."""
    return _fill_email_and_continue(page, email)


# ── Arena Account dataclass & manager ────────────────────────────────────────


@dataclass
class ArenaAccount:
    name: str
    email: str
    password: str = ""
    cookies: list = field(default_factory=list)
    created_at: str = ""
    last_video_at: str = ""
    rate_limited_at: str = ""

    def seconds_since_last_video(self) -> float:
        if not self.last_video_at:
            return float("inf")
        try:
            ts = time.mktime(time.strptime(self.last_video_at, "%Y-%m-%dT%H:%M:%S"))
            return time.time() - ts
        except (ValueError, OverflowError):
            return float("inf")

    def is_available(self, cooldown: int = DEFAULT_COOLDOWN) -> bool:
        return self.seconds_since_last_video() >= cooldown

    def cooldown_remaining(self, cooldown: int = DEFAULT_COOLDOWN) -> int:
        elapsed = self.seconds_since_last_video()
        return max(0, int(cooldown - elapsed))

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "email": self.email,
            "password": self.password,
            "cookies": self.cookies,
            "created_at": self.created_at,
            "last_video_at": self.last_video_at,
            "rate_limited_at": self.rate_limited_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ArenaAccount":
        return cls(
            name=data["name"],
            email=data.get("email", ""),
            password=data.get("password", ""),
            cookies=data.get("cookies", []),
            created_at=data.get("created_at", data.get("added_at", "")),
            last_video_at=data.get("last_video_at", data.get("last_used", "")),
            rate_limited_at=data.get("rate_limited_at", ""),
        )


class ArenaAccountManager:
    """
    Manage Arena AI accounts with 24-hour per-account cooldowns.

    Accounts are stored in credentials/arena_accounts.json.
    Compatible with the format used by arena_flow.py.
    """

    def __init__(self, credentials_dir: Path, cooldown: int = DEFAULT_COOLDOWN):
        self._creds_dir = credentials_dir
        self._creds_dir.mkdir(parents=True, exist_ok=True)
        self._accounts_file = self._creds_dir / "arena_accounts.json"
        self._accounts: list[ArenaAccount] = []
        self._next_account_index = 1
        self._cooldown = cooldown
        self._mail = TempMailClient()
        self._load()

    # ── Persistence ──────────────────────────────────────────────────

    def _load(self):
        if not self._accounts_file.exists():
            self._accounts = []
            self._next_account_index = 1
            return
        try:
            data = json.loads(self._accounts_file.read_text())
            self._accounts = [
                ArenaAccount.from_dict(a) for a in data.get("accounts", [])
            ]

            # Keep a monotonic account id cursor so failed account creations
            # do not repeatedly reuse arena_001 in logs.
            max_seen_idx = 0
            for acc in self._accounts:
                m = re.match(r"^arena_(\d+)$", acc.name or "")
                if m:
                    max_seen_idx = max(max_seen_idx, int(m.group(1)))
            stored_idx = data.get("current_index", 0)
            try:
                stored_idx = int(stored_idx)
            except (TypeError, ValueError):
                stored_idx = 0
            self._next_account_index = max(max_seen_idx + 1, stored_idx)
            if self._next_account_index <= 0:
                self._next_account_index = 1

            logger.info(
                "Loaded %d Arena accounts from %s",
                len(self._accounts), self._accounts_file,
            )
        except Exception as e:
            logger.error("Failed to load Arena accounts: %s", e)
            self._accounts = []
            self._next_account_index = 1

    def _save(self):
        data = {
            "accounts": [a.to_dict() for a in self._accounts],
            "current_index": self._next_account_index,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._accounts_file.write_text(json.dumps(data, indent=2))

    # ── Queries ──────────────────────────────────────────────────────

    def account_count(self) -> int:
        return len(self._accounts)

    def get_available_account(self) -> Optional[ArenaAccount]:
        """Return the first account whose 24 h cooldown has expired, or None.

        Accounts with email+password are accepted even without stored cookies
        since the pipeline will login fresh with credentials.
        """
        for acc in self._accounts:
            if acc.is_available(self._cooldown) and (acc.cookies or (acc.email and acc.password)):
                return acc
        return None

    def has_available_account(self) -> bool:
        return self.get_available_account() is not None

    def should_create_new(self, limit: int) -> bool:
        """Return True if we haven't hit the account limit yet."""
        return len(self._accounts) < limit

    def get_next_account_for_video(
        self, account_limit: int, proxy_url: str = "",
        page=None, ctx=None,
    ) -> Optional["ArenaAccount"]:
        """Pick or create the account for the next video.

          Strategy:
             1. Prefer an existing cooled-down account with cookies.
             2. If none are available and under *account_limit* → create a new
                 headless account.
             3. If at/over *limit* and all cooling down → wait for the soonest
                 one to become available.

        Returns None only if account creation fails.
        """
        available = self.get_available_account()
        if available:
            return available

        # 2. No available account; if under limit, create a new one.
        if self.should_create_new(account_limit):
            logger.info(
                "No cooled-down account available (%d/%d) — creating new account (headless)",
                len(self._accounts), account_limit,
            )
            return self.create_account_headless(proxy_url)

        # 3. At limit and all on cooldown → wait for the soonest one.
        return self._wait_for_available_account()

    def _wait_for_available_account(self) -> Optional["ArenaAccount"]:
        """Block until any account's 24 h cooldown expires, then return it."""
        if not self._accounts:
            return None

        soonest = min(self._accounts, key=lambda a: a.cooldown_remaining(self._cooldown))
        wait = soonest.cooldown_remaining(self._cooldown)

        if wait <= 0:
            return soonest

        logger.info(
            "All %d accounts on cooldown — waiting %d s for %s",
            len(self._accounts), wait, soonest.name,
        )
        time.sleep(wait + 2)          # +2 s safety margin
        self._load()                   # refresh in case external edits
        return self.get_available_account()

    def _next_name(self) -> str:
        existing = {a.name for a in self._accounts}
        while True:
            name = f"arena_{self._next_account_index:03d}"
            self._next_account_index += 1
            if name not in existing:
                # Persist cursor reservation so failed creations still move
                # the sequence forward and logs remain unambiguous.
                self._save()
                return name

    # ── Headless account creation (no browser) ───────────────────────

    def create_account_headless(self, proxy_url: str = "") -> Optional[ArenaAccount]:
        """Create a new Arena account.

        Tries botasaurus browser-based signup first (better Cloudflare/recaptcha
        handling), then falls back to pure HTTP API flow.

        The account is saved with email + password so the pipeline can
        always login fresh instead of relying on stored cookies.

        Raises ArenaRateLimitError on rate limits.
        """
        account_name = self._next_name()
        logger.info("=== Creating Arena account %s ===", account_name)

        result = None

        # Try botasaurus browser-based signup first
        try:
            from pipeline.botasaurus_adapter import botasaurus_create_account
            result = botasaurus_create_account()
            if result and result.get("email") and result.get("password"):
                logger.info("Account created via botasaurus: %s", result["email"])
            else:
                logger.warning("Botasaurus account creation returned incomplete result, falling back to HTTP")
                result = None
        except Exception as e:
            logger.warning("Botasaurus account creation failed: %s — falling back to HTTP", e)
            result = None

        # Fallback to headless HTTP flow
        if not result:
            try:
                result = _create_account_headless(proxy_url)
            except ArenaRateLimitError:
                raise
            except Exception as e:
                logger.error("Headless account creation failed: %s", e)
                return None

        # Validate cookies if we got any
        cookies = result.get("cookies", [])
        if cookies:
            valid, reason = _validate_account_cookies(cookies, proxy_url)
            if not valid:
                logger.warning(
                    "Cookies for %s are unusable (%s) — account saved with email/password only",
                    account_name, reason,
                )
                cookies = []

        # Always save with email + password (cookies are optional)
        if not result.get("email") or not result.get("password"):
            logger.error("Account %s missing email or password — discarding", account_name)
            return None

        account = ArenaAccount(
            name=account_name,
            email=result["email"],
            password=result["password"],
            cookies=cookies,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )
        self._accounts.append(account)
        self._save()
        logger.info(
            "Account %r saved (email=%s, cookies=%d)",
            account_name, account.email, len(account.cookies),
        )
        return account

    def refresh_cookies(self, account: ArenaAccount, proxy_url: str = "") -> bool:
        """Re-login headlessly and update stored cookies for an account."""
        if not account.email or not account.password:
            logger.warning("Cannot refresh cookies — no email/password for %s", account.name)
            return False
        try:
            cookies = _login_headless(account.email, account.password, proxy_url)
            account.cookies = cookies
            self._save()
            logger.info("Refreshed %d cookies for %s", len(cookies), account.name)
            return True
        except Exception as e:
            logger.error("Cookie refresh failed for %s: %s", account.name, e)
            return False

    # ── Browser-based account creation (legacy, kept for reference) ──

    def create_new_account(self, page, ctx) -> Optional[ArenaAccount]:
        """
        Full signup flow for arena.ai using a temp inbox.

        Flow: get email from mailticking → go to Arena → fill email + password
        → Create Account → go to mailticking → check mails → get activation
        link → open it → login → save cookies.

        Creates a new account per video until limit, then rotates.
        """
        account_name = self._next_name()
        logger.info("=== Creating Arena account %s ===", account_name)

        # Generate password upfront (Arena requires it during registration)
        account_password = _generate_arena_password()

        # Get temp email
        try:
            inbox = self._mail.create_inbox()
        except Exception as e:
            logger.error("Could not create temp inbox: %s", e)
            return None

        # Clear Arena cookies for fresh visitor
        try:
            ctx.clear_cookies()
            logger.info("Cleared browser cookies for fresh signup")
        except Exception as e:
            logger.warning("Could not clear cookies: %s", e)

        # Navigate to arena.ai
        navigate_to_arena(page)
        time.sleep(2)
        _accept_cookies(page)

        if not _open_login_dialog(page):
            logger.error("Could not open login dialog")
            return None

        # Try up to 10 different emails if Arena says the email already exists.
        # MailTicking collects multiple addresses upfront.
        max_email_attempts = 10

        for attempt in range(max_email_attempts):
            if attempt > 0:
                logger.info("Retrying with a fresh email (attempt %d/%d)...",
                            attempt + 1, max_email_attempts)
                try:
                    inbox = self._mail.create_inbox()
                except Exception as e:
                    logger.error("Could not create new temp inbox on retry: %s", e)
                    break

                # Re-navigate and re-open dialog for fresh state
                navigate_to_arena(page)
                time.sleep(2)
                _accept_cookies(page)
                if not _open_login_dialog(page):
                    logger.error("Could not re-open login dialog on retry")
                    return None

            # Fill email and click "Continue with email"
            if not _fill_email_and_continue(page, inbox.address):
                logger.error("Could not fill email / click Continue with email")
                return None

            # Fill the Create Account form and submit
            result = _fill_create_account_form(page, inbox.address,
                                                password=account_password,
                                                name="Arena User")

            if result is True:
                break  # Success — proceed to verification

            if result == "login_form":
                logger.warning("Email %s already registered on Arena (attempt %d/%d)",
                               inbox.address, attempt + 1, max_email_attempts)
                page.keyboard.press("Escape")
                time.sleep(1)
                continue

            if result == "rate_limit":
                logger.warning("Arena rate limited (attempt %d/%d) — raising for proxy rotation",
                               attempt + 1, max_email_attempts)
                page.keyboard.press("Escape")
                raise ArenaRateLimitError("Arena rate limited during account creation")

            logger.warning("Create Account form not available (attempt %d/%d)",
                           attempt + 1, max_email_attempts)
            page.keyboard.press("Escape")
            time.sleep(1)
        else:
            logger.error("All %d email attempts failed", max_email_attempts)
            return None

        # Verify we see the "Verify your email" message
        try:
            body = (page.inner_text("body") or "")[:1000].lower()
            if "verify" not in body and "verification" not in body and "sent" not in body:
                logger.warning("Expected verification message but didn't find it")
        except Exception:
            pass

        # Wait for verification email from mailticking
        logger.info("Waiting for verification email to %s...", inbox.address)
        message = self._mail.wait_for_message(inbox, timeout_s=240, poll_s=5)
        self._mail.cleanup()

        if not message:
            logger.error("No email received within timeout for %s", inbox.address)
            return None

        # Extract and navigate to verification link
        verify_link = self._mail.extract_verification_link(message)
        if verify_link:
            logger.info("Opening verification link...")
            try:
                page.goto(verify_link, wait_until="domcontentloaded", timeout=60_000)
                time.sleep(5)
                wait_for_cloudflare(page)
            except Exception as e:
                logger.warning("Verification link navigation failed: %s", e)
        else:
            otp = self._mail.extract_otp_code(message)
            if otp:
                logger.info("Submitting OTP code: %s", otp)
                _submit_otp(page, otp)
                time.sleep(3)
            else:
                logger.error("No verification link or OTP found in email")
                return None

        time.sleep(3)

        # Handle password setup page if Arena redirects to /auth/set-password
        if not _set_password_after_verification(page, account_password):
            logger.error("Failed to set password after verification")
            return None

        time.sleep(3)

        # Navigate to video page to confirm login
        navigate_to_arena(page, ARENA_VIDEO_PATH)
        time.sleep(3)

        if not is_arena_logged_in(page):
            logger.warning("Not logged in after signup — account creation may have failed")
            return None

        logger.info("Logged in successfully as %s", inbox.address)

        # Save cookies
        cookies = self._extract_cookies(ctx)
        if not cookies:
            logger.error("Failed to extract auth cookies for %s", account_name)
            return None

        account = ArenaAccount(
            name=account_name,
            email=inbox.address,
            password=account_password,
            cookies=cookies,
            created_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            last_video_at="",
            rate_limited_at="",
        )
        self._accounts.append(account)
        self._save()
        logger.info("Account %r created and saved (%d cookies)", account_name, len(cookies))
        return account

    def _extract_cookies(self, ctx) -> list[dict]:
        try:
            all_cookies = ctx.cookies([ARENA_URL])
        except Exception as e:
            logger.error("Failed to read cookies: %s", e)
            return []

        pw_cookies = []
        for c in all_cookies:
            pw_cookies.append({
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain", ""),
                "path": c.get("path", "/"),
                "expires": c.get("expires", -1),
                "httpOnly": c.get("httpOnly", False),
                "secure": c.get("secure", True),
                "sameSite": c.get("sameSite", "Lax"),
            })

        has_auth = any(
            c["name"] == ARENA_AUTH_COOKIE and c["value"] for c in pw_cookies
        )
        if not has_auth:
            logger.warning("No %r cookie found", ARENA_AUTH_COOKIE)
            # Still save all cookies — arena may use different cookie names in future
            return pw_cookies if pw_cookies else []

        keep = [c for c in pw_cookies if c["name"] in ARENA_SAVE_COOKIES]
        return keep if keep else pw_cookies

    # ── Tracking ─────────────────────────────────────────────────────

    def mark_video_generated(self, account_name: str):
        """Record that this account just generated a video (starts 24 h cooldown)."""
        for acc in self._accounts:
            if acc.name == account_name:
                acc.last_video_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save()
                logger.info(
                    "Marked %s as used — next available in %ds",
                    account_name, self._cooldown,
                )
                return
        logger.warning("Account %s not found for marking", account_name)

    def mark_rate_limited(self, account_name: str):
        """Record that this account got rate-limited."""
        for acc in self._accounts:
            if acc.name == account_name:
                acc.rate_limited_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                acc.last_video_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save()
                logger.info("Marked %s as rate-limited", account_name)
                return

    def apply_cookies(self, ctx, page, account: ArenaAccount,
                      proxy_url: str = "") -> bool:
        """Inject saved cookies into the browser context and verify login.

        If the existing cookies fail (expired), tries a headless re-login
        to obtain fresh cookies before giving up.
        """
        if not account.cookies:
            # No stored cookies — try headless login to get them
            if account.email and account.password:
                if not self.refresh_cookies(account, proxy_url):
                    return False
            else:
                return False

        try:
            ctx.clear_cookies()
            ctx.add_cookies(account.cookies)
            page.goto(ARENA_URL, wait_until="domcontentloaded", timeout=45_000)
            time.sleep(3)
            wait_for_cloudflare(page)
            _accept_cookies(page)
            logger.info("Applied %d cookies for %s", len(account.cookies), account.name)

            if is_arena_logged_in(page):
                return True

            # Cookies expired — try headless refresh
            logger.info("Cookies expired for %s — refreshing via headless login", account.name)
            if self.refresh_cookies(account, proxy_url):
                ctx.clear_cookies()
                ctx.add_cookies(account.cookies)
                page.reload(wait_until="domcontentloaded", timeout=45_000)
                time.sleep(3)
                wait_for_cloudflare(page)
                return is_arena_logged_in(page)
            return False
        except Exception as e:
            logger.warning("Failed to apply cookies for %s: %s", account.name, e)
            return False
