#!/usr/bin/env python3
"""
arena_flow.py — Full end-to-end Arena AI automation loop.

Based on scrape_grok_flow.py, adapted for arena.ai with:
  1. Auto account creation (temp mail via mail.tm)
  2. Automatic email-link verification and cookie persistence
  3. Continuous video generation loop using saved cookies

Usage:
    # Create one new account, generate 5 videos then keep looping:
    python arena_flow.py

    # Specify a custom prompt and disable headless (visible browser):
    python arena_flow.py --prompt "Astronaut surfing on Saturn's rings" --no-headless

    # Create 3 accounts and loop indefinitely:
    python arena_flow.py --create-accounts 3 --loop

    # Skip account creation, just use saved cookies and generate:
    python arena_flow.py --skip-create --prompt "Futuristic city at night"
"""

import argparse
import itertools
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
from pathlib import Path
from typing import Optional

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────

PROJECT_ROOT = Path(__file__).parent
CREDENTIALS_DIR = PROJECT_ROOT / "credentials"
ARENA_ACCOUNTS_FILE = CREDENTIALS_DIR / "arena_accounts.json"
DOWNLOAD_DIR = PROJECT_ROOT / "data" / "temp_clips"
DEBUG_DIR = PROJECT_ROOT / "data" / "debug"

ARENA_URL = "https://arena.ai"
ARENA_VIDEO_PATH = "/video"

CDP_PORT = 9224  # Dedicated port for this script (avoids conflicts)

# Cookies that confirm a valid Arena session
ARENA_AUTH_COOKIE = "arena-auth-prod-v1"
ARENA_AUTH_COOKIES = {"arena-auth-prod-v1", "arena-auth-prod-v1-code-verifier"}
ARENA_AUX_COOKIES = {"cf_clearance", "__cf_bm", "user_country_code"}
ARENA_SAVE_COOKIES = ARENA_AUTH_COOKIES | ARENA_AUX_COOKIES

CHROME_PATHS = [
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]

MAIL_TM_BASE = "https://api.mail.tm"

# Default video prompts used when no --prompt is given (rotated in loop)
DEFAULT_PROMPTS = [
    "A cinematic drone shot flying over a dense futuristic city at golden hour, 4K",
    "An astronaut walking on the surface of Mars, red dust swirling, epic landscape",
    "A lone wolf running through a snow-covered forest at night under the northern lights",
    "Deep ocean underwater scene, bioluminescent jellyfish drifting past coral reefs",
    "A timelapse of storm clouds forming over a mountain range, dramatic lightning",
]

# ── Temp-mail helpers (mail.tm) ──────────────────────────────────────────────


class TempInbox:
    """Lightweight holder for a mail.tm temporary inbox."""

    def __init__(self, address: str, password: str, token: str):
        self.address = address
        self.password = password
        self.token = token


class TempMailClient:
    """Minimal mail.tm REST client."""

    def __init__(self):
        self._s = requests.Session()
        self._s.headers.update({"Accept": "application/json"})

    def _req(self, method: str, path: str, token: str = "", **kw):
        hdrs = kw.pop("headers", {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        resp = self._s.request(method, f"{MAIL_TM_BASE}{path}", headers=hdrs, timeout=30, **kw)
        if resp.status_code >= 400:
            raise RuntimeError(f"mail.tm {method}{path} -> {resp.status_code}: {resp.text[:200]}")
        return resp.json() if resp.text else {}

    def create_inbox(self) -> TempInbox:
        domains = self._req("GET", "/domains?page=1")
        domain_list = domains.get("hydra:member", [])
        if not domain_list:
            raise RuntimeError("mail.tm: no domains available")
        domain = domain_list[0]["domain"]
        local = "arena" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        address = f"{local}@{domain}"
        password = "Ar_" + "".join(random.choices(string.ascii_letters + string.digits, k=14))
        self._req("POST", "/accounts", json={"address": address, "password": password})
        tok = self._req("POST", "/token", json={"address": address, "password": password}).get("token", "")
        if not tok:
            raise RuntimeError("mail.tm: failed to get auth token")
        logger.info("Temp inbox created: %s", address)
        return TempInbox(address=address, password=password, token=tok)

    def wait_for_message(
        self,
        inbox: TempInbox,
        timeout_s: int = 240,
        poll_s: int = 5,
    ) -> Optional[dict]:
        """Wait until a message arrives; return the full message dict or None."""
        deadline = time.time() + timeout_s
        seen: set = set()
        while time.time() < deadline:
            data = self._req("GET", "/messages?page=1", token=inbox.token)
            for msg in data.get("hydra:member", []):
                mid = msg.get("id", "")
                if mid in seen:
                    continue
                seen.add(mid)
                full = self._req("GET", f"/messages/{mid}", token=inbox.token)
                logger.info("New message: subject=%r", full.get("subject", ""))
                return full
            time.sleep(poll_s)
        return None

    def extract_verification_link(self, message: dict) -> Optional[str]:
        """Return the first https://arena.ai/… URL found in the message body."""
        body = " ".join(
            str(message.get(k, ""))
            for k in ("subject", "intro", "text", "html")
        )
        # Try arena.ai specific verify/confirm link
        for pattern in [
            r'https://arena\.ai/[^\s"\'<>]+verify[^\s"\'<>]*',
            r'https://arena\.ai/[^\s"\'<>]+confirm[^\s"\'<>]*',
            r'https://arena\.ai/[^\s"\'<>]+auth[^\s"\'<>]*',
            r'https://[^\s"\'<>]*arena[^\s"\'<>]*/[^\s"\'<>]*token[^\s"\'<>]*',
            r'https://[^\s"\'<>]+\?[^\s"\'<>]*token=[^\s"\'<>]+',
        ]:
            m = re.search(pattern, body, re.IGNORECASE)
            if m:
                url = m.group(0).rstrip(".,;)")
                logger.info("Found verification link: %s", url)
                return url
        # Fall back: first https link in the body
        m = re.search(r'https://[^\s"\'<>]{20,}', body)
        if m:
            url = m.group(0).rstrip(".,;)")
            logger.info("Fallback verification link: %s", url)
            return url
        return None

    def extract_otp_code(self, message: dict) -> Optional[str]:
        """Extract a 6-digit OTP from the message body if no link was found."""
        body = " ".join(str(message.get(k, "")) for k in ("subject", "intro", "text", "html"))
        m = re.search(r"\b(\d{6})\b", body)
        return m.group(1) if m else None


# ── Chrome helpers ────────────────────────────────────────────────────────────


def _find_chrome() -> Optional[str]:
    for p in CHROME_PATHS:
        if os.path.isfile(p):
            return p
    return None


def _kill_cdp_port(port: int):
    try:
        r = subprocess.run(["lsof", "-ti", f":{port}"], capture_output=True, text=True, timeout=5)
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


def _remove_locks(profile_dir: Path):
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = profile_dir / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass


def launch_chrome(profile_dir: Path, port: int = CDP_PORT, headless: bool = True) -> subprocess.Popen:
    """Kill stale CDP process, clean locks, launch Chrome, wait for CDP ready."""
    chrome = _find_chrome()
    if not chrome:
        raise RuntimeError(
            "Chrome/Chromium not found. Install with:\n"
            "  sudo apt install -y google-chrome-stable"
        )

    _kill_cdp_port(port)
    profile_dir.mkdir(parents=True, exist_ok=True)
    _remove_locks(profile_dir)

    if not headless and not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0.0"

    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={str(profile_dir)}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-setuid-sandbox",
        "--disable-popup-blocking",
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--disable-infobars",
        "--window-size=1920,1080",
        "--lang=en-US,en",
        "--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.append("about:blank")

    log_path = PROJECT_ROOT / "data" / "arena_chrome_stderr.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    chrome_log = open(log_path, "w")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=chrome_log)

    # Wait for CDP ready
    cdp_url = f"http://127.0.0.1:{port}/json/version"
    for i in range(30):
        time.sleep(1)
        try:
            resp = urllib.request.urlopen(cdp_url, timeout=2)
            if "webSocketDebuggerUrl" in resp.read().decode():
                logger.info("Chrome CDP ready (took %ds)", i + 1)
                return proc
        except Exception:
            pass
    proc.kill()
    raise RuntimeError(f"Chrome did not start on port {port}")


def connect_playwright(port: int = CDP_PORT):
    """Connect Playwright to running Chrome CDP. Returns (playwright, browser, ctx, page)."""
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return pw, browser, ctx, page


# ── Page helpers ──────────────────────────────────────────────────────────────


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


def is_logged_in(page) -> bool:
    """Return True if the current page indicates an authenticated session."""
    url = (page.url or "").lower()
    if any(k in url for k in ("/login", "/signin", "/auth/sign")):
        return False

    # Login button visible → not logged in
    try:
        for sel in [
            'button:has-text("Log in")',
            'button:has-text("Login")',
            'button:has-text("Sign in")',
            'a:has-text("Log in")',
            'a:has-text("Login")',
            'a:has-text("Sign in")',
        ]:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return False
    except Exception:
        pass

    # Check for the editor prompt input — only visible when authenticated
    try:
        inp = page.query_selector('[contenteditable="true"]')
        if inp and inp.is_visible():
            return True
    except Exception:
        pass

    try:
        body = (page.inner_text("body") or "")[:600].lower()
        if "log in" in body or "sign in" in body or "sign up" in body:
            return False
    except Exception:
        pass
    return True


def navigate_to_arena(page, path: str = ""):
    """Navigate to arena.ai (+ optional path) and handle Cloudflare."""
    url = ARENA_URL.rstrip("/") + path
    logger.info("Navigating to %s", url)
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(3)
    wait_for_cloudflare(page)


def dump_page_snapshot(page, label: str = ""):
    """Print a compact snapshot of the page for debugging."""
    print(f"\n{'='*70}")
    print(f"  SNAPSHOT: {label}")
    print(f"  URL: {page.url}")
    print(f"{'='*70}")
    try:
        body = (page.inner_text("body") or "")[:800]
        print(f"  BODY: {body[:800]}")
    except Exception as e:
        print(f"  BODY: <error: {e}>")
    try:
        buttons = page.evaluate("""() => {
            return [...document.querySelectorAll('button, [role="button"], a[role="button"]')]
              .map(el => {
                const r = el.getBoundingClientRect();
                return {
                  text: (el.textContent||'').trim().substring(0,80),
                  aria: el.getAttribute('aria-label')||'',
                  vis: r.width>0&&r.height>0,
                  dis: el.disabled||false,
                };
              });
        }""")
        visible_btns = [b for b in buttons if b["vis"]]
        print(f"\n  BUTTONS ({len(visible_btns)} visible of {len(buttons)} total):")
        for b in visible_btns[:20]:
            dis = " [DISABLED]" if b["dis"] else ""
            print(f"    {dis} text={b['text']!r} aria={b['aria']!r}")
    except Exception:
        pass
    print(f"{'='*70}\n")


# ── Cookie persistence ────────────────────────────────────────────────────────


def _next_arena_name() -> str:
    """Return the next available arena_verified_NNN name."""
    if not ARENA_ACCOUNTS_FILE.exists():
        return "arena_verified_001"
    try:
        data = json.loads(ARENA_ACCOUNTS_FILE.read_text())
        existing = {a["name"] for a in data.get("accounts", [])}
    except Exception:
        existing = set()
    idx = 1
    while True:
        name = f"arena_verified_{idx:03d}"
        if name not in existing:
            return name
        idx += 1


def save_cookies_to_file(ctx, account_name: str) -> bool:
    """Extract Arena auth cookies from the browser context and save to JSON."""
    try:
        all_cookies = ctx.cookies([ARENA_URL])
    except Exception as e:
        logger.error("Failed to read cookies: %s", e)
        return False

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

    # Verify we have the required session cookie
    has_auth = any(
        c["name"] == ARENA_AUTH_COOKIE and c["value"]
        for c in pw_cookies
    )
    if not has_auth:
        logger.warning("No %r cookie found — not saving", ARENA_AUTH_COOKIE)
        return False

    # Filter to auth + auxiliary cookies only
    keep = [c for c in pw_cookies if c["name"] in ARENA_SAVE_COOKIES]
    if not keep:
        logger.warning("No saveable cookies found")
        return False

    CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)

    if ARENA_ACCOUNTS_FILE.exists():
        try:
            data = json.loads(ARENA_ACCOUNTS_FILE.read_text())
        except Exception:
            data = {"accounts": [], "current_index": 0}
    else:
        data = {"accounts": [], "current_index": 0}

    # Update existing account or append
    for acc in data["accounts"]:
        if acc["name"] == account_name:
            acc["cookies"] = keep
            acc["added_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            acc["rate_limited_at"] = ""
            break
    else:
        data["accounts"].append({
            "name": account_name,
            "cookies": keep,
            "added_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "last_used": "",
            "rate_limited_at": "",
        })

    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    ARENA_ACCOUNTS_FILE.write_text(json.dumps(data, indent=2))
    logger.info("Saved account %r with %d cookies to %s", account_name, len(keep), ARENA_ACCOUNTS_FILE)
    return True


def load_best_account() -> Optional[dict]:
    """Return the first account dict with a valid auth cookie, or None."""
    if not ARENA_ACCOUNTS_FILE.exists():
        return None
    try:
        data = json.loads(ARENA_ACCOUNTS_FILE.read_text())
    except Exception:
        return None
    for acc in data.get("accounts", []):
        cookies = acc.get("cookies", [])
        if any(c.get("name") == ARENA_AUTH_COOKIE and c.get("value") for c in cookies):
            return acc
    return None


def apply_cookies(ctx, page, cookies: list) -> bool:
    """Inject saved cookies into the browser context and reload."""
    if not cookies:
        return False

    # Sanitize cookies for Playwright: ensure every entry has either a url or
    # a valid domain + path so that add_cookies() doesn't silently drop them.
    ARENA_DOMAIN = ".arena.ai"
    sanitized = []
    for c in cookies:
        name = c.get("name", "").strip()
        value = c.get("value", "")
        if not name:
            continue
        entry = {
            "name": name,
            "value": str(value),
            "domain": c.get("domain") or ARENA_DOMAIN,
            "path": c.get("path") or "/",
            "secure": bool(c.get("secure", True)),
            "sameSite": c.get("sameSite") or "Lax",
        }
        # Preserve expiry only when it's a positive integer (not -1 / None)
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            entry["expires"] = int(expires)
        # Preserve httpOnly flag
        if "httpOnly" in c:
            entry["httpOnly"] = bool(c["httpOnly"])
        sanitized.append(entry)

    if not sanitized:
        logger.warning("apply_cookies: no valid cookies to inject")
        return False

    try:
        ctx.clear_cookies()
        # Inject one cookie at a time so a single bad entry doesn't block the rest
        injected = 0
        for entry in sanitized:
            try:
                ctx.add_cookies([entry])
                injected += 1
            except Exception as e:
                logger.debug("Skipping cookie %r: %s", entry.get("name"), e)

        if injected == 0:
            logger.warning("apply_cookies: failed to inject any cookie")
            return False

        logger.info("Injected %d/%d cookies", injected, len(sanitized))
        page.goto(ARENA_URL, wait_until="domcontentloaded", timeout=45_000)
        time.sleep(3)
        wait_for_cloudflare(page)
        return True
    except Exception as e:
        logger.warning("Failed to apply cookies: %s", e)
        return False


# ── Account creation (arena.ai signup) ───────────────────────────────────────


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


def open_signup_form(page) -> bool:
    """Find and click the Sign Up / Create account button."""
    return _click_first(page, [
        'button:has-text("Sign up")',
        'a:has-text("Sign up")',
        'button:has-text("Create account")',
        'a:has-text("Create account")',
        '[role="button"]:has-text("Sign up")',
        'button:has-text("Get started")',
        'a:has-text("Get started")',
    ])


def fill_email_field(page, email: str) -> bool:
    """Fill the email input and confirm with Continue/Sign up."""
    for sel in [
        'input[type="email"]',
        'input[name="email"]',
        'input[autocomplete="email"]',
        'input[placeholder*="mail" i]',
        'input[placeholder*="email" i]',
    ]:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(email)
                logger.info("Filled email: %s", email)
                time.sleep(0.5)
                # Click Continue / Submit
                _click_first(page, [
                    'button[type="submit"]',
                    'button:has-text("Continue")',
                    'button:has-text("Sign up")',
                    'button:has-text("Next")',
                    'button:has-text("Send")',
                ])
                time.sleep(1.5)
                return True
        except Exception:
            continue
    return False


def submit_otp(page, code: str) -> bool:
    """Enter a 6-digit OTP into the code input(s) and submit."""
    # Split inputs
    try:
        otp_inputs = page.query_selector_all(
            'input[inputmode="numeric"], input[autocomplete="one-time-code"]'
        )
        if len(otp_inputs) >= 4:
            for i, ch in enumerate(code[:len(otp_inputs)]):
                otp_inputs[i].fill(ch)
            time.sleep(0.5)
            _click_first(page, ['button[type="submit"]', 'button:has-text("Verify")', 'button:has-text("Continue")'])
            return True
    except Exception:
        pass

    # Single input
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
                _click_first(page, ['button[type="submit"]', 'button:has-text("Verify")', 'button:has-text("Continue")'])
                return True
        except Exception:
            continue

    try:
        page.keyboard.press("Enter")
        return True
    except Exception:
        return False


def create_arena_account(page, ctx, mail: TempMailClient) -> Optional[str]:
    """
    Full signup flow for arena.ai using a temp inbox.

    Returns the account name if successful, None otherwise.
    """
    logger.info("=== Starting Arena AI account creation ===")
    account_name = _next_arena_name()

    # Create temp inbox
    try:
        inbox = mail.create_inbox()
    except Exception as e:
        logger.error("Could not create temp inbox: %s", e)
        return None

    # Navigate to arena.ai home
    navigate_to_arena(page)
    time.sleep(2)
    dump_page_snapshot(page, "Arena home before signup")

    # Open signup form
    if not open_signup_form(page):
        logger.warning("Could not find Sign Up button — trying direct /signup URL")
        for path in ["/signup", "/register", "/auth/signup", "/auth/sign-up"]:
            try:
                page.goto(ARENA_URL + path, wait_until="domcontentloaded", timeout=30_000)
                time.sleep(2)
                if open_signup_form(page):
                    break
                # Maybe the page IS already a signup form
                if page.query_selector('input[type="email"]'):
                    break
            except Exception:
                continue
    time.sleep(1.5)
    dump_page_snapshot(page, "After opening signup")

    # Fill in email
    if not fill_email_field(page, inbox.address):
        logger.error("Could not fill email field for signup")
        return None

    time.sleep(3)
    dump_page_snapshot(page, "After email submission")

    # Wait for verification email
    logger.info("Waiting for verification email to %s...", inbox.address)
    message = mail.wait_for_message(inbox, timeout_s=240, poll_s=5)
    if not message:
        logger.error("No email received within timeout for %s", inbox.address)
        return None

    # Try verification link first, fall back to OTP code
    verify_link = mail.extract_verification_link(message)
    if verify_link:
        logger.info("Clicking verification link: %s", verify_link)
        try:
            page.goto(verify_link, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(4)
            wait_for_cloudflare(page)
        except Exception as e:
            logger.warning("Verification link navigation failed: %s", e)
    else:
        otp = mail.extract_otp_code(message)
        if otp:
            logger.info("Submitting OTP code: %s", otp)
            if not submit_otp(page, otp):
                logger.warning("OTP submission may have failed")
            time.sleep(3)
        else:
            logger.error("No verification link or OTP found in email")
            return None

    time.sleep(3)
    dump_page_snapshot(page, "After verification")

    # Navigate to video page to confirm login
    navigate_to_arena(page, ARENA_VIDEO_PATH)
    time.sleep(3)

    if not is_logged_in(page):
        logger.warning("Not logged in after signup — account creation may have failed")
        dump_page_snapshot(page, "Not logged in after signup")
        return None

    logger.info("✅ Logged in successfully as %s", inbox.address)

    # Save cookies
    if not save_cookies_to_file(ctx, account_name):
        logger.error("Failed to save cookies for %s", account_name)
        return None

    logger.info("✅ Account %r created and cookies saved", account_name)
    return account_name


# ── Video generation ──────────────────────────────────────────────────────────


def _get_all_video_urls(page) -> set:
    try:
        urls = page.evaluate("""() => {
            const urls = new Set();
            document.querySelectorAll('video').forEach(v => {
                const s = v.src || v.currentSrc || '';
                if (s) urls.add(s);
                v.querySelectorAll('source').forEach(src => {
                    const ss = src.src || '';
                    if (ss) urls.add(ss);
                });
            });
            document.querySelectorAll('[src*=".mp4"]').forEach(el => {
                urls.add(el.src || el.getAttribute('src'));
            });
            return [...urls].filter(u => u && !u.includes('thumbnail'));
        }""")
        return set(urls)
    except Exception:
        return set()


def _select_video_mode(page):
    """Ensure the arena.ai /video page is set to Video generation mode."""
    try:
        # Direct 'Video' button
        for sel in ['button:has-text("Video")', 'button >> text="Video"']:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    logger.info("Selected Video mode via button")
                    time.sleep(1)
                    return
            except Exception:
                continue

        # JS scan
        clicked = page.evaluate("""() => {
            for (const el of document.querySelectorAll('button')) {
                if ((el.textContent||'').trim() === 'Video') { el.click(); return true; }
            }
            return false;
        }""")
        if clicked:
            logger.info("Selected Video mode via JS")
            time.sleep(1)
    except Exception as e:
        logger.debug("_select_video_mode: %s", e)


def _dismiss_popups(page):
    """Dismiss any modal dialogs or overlays that block the prompt input."""
    try:
        # Click common dismiss buttons
        for sel in [
            'button:has-text("Got it")',
            'button:has-text("OK")',
            'button:has-text("Dismiss")',
            'button:has-text("Close")',
            'button[aria-label="Close"]',
            'button[aria-label="Dismiss"]',
            '[role="dialog"] button',
        ]:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    logger.debug("Dismissed popup via: %s", sel)
                    time.sleep(0.5)
            except Exception:
                continue

        # Remove overlay backdrops via JS
        page.evaluate("""() => {
            document.querySelectorAll('[role="dialog"],[role="alertdialog"]').forEach(el => {
                const style = window.getComputedStyle(el);
                if (style.display !== 'none' && style.visibility !== 'hidden') {
                    try { el.remove(); } catch(e) {}
                }
            });
        }""")
        time.sleep(0.3)
        page.keyboard.press("Escape")
        time.sleep(0.5)
    except Exception as e:
        logger.debug("_dismiss_popups: %s", e)


def _fill_and_submit(page, prompt_text: str):
    """Type the prompt into the editor and submit."""
    inp = page.query_selector('[contenteditable="true"].tiptap')
    if not inp or not inp.is_visible():
        inp = page.query_selector('[contenteditable="true"]')
    if not inp:
        raise RuntimeError("Prompt input not found on page")

    inp.evaluate("el => { el.scrollIntoView({block:'center'}); el.focus(); }")
    time.sleep(0.3)
    page.keyboard.press("Control+a")
    time.sleep(0.1)
    page.keyboard.press("Backspace")
    time.sleep(0.2)
    page.keyboard.type(prompt_text, delay=8)
    time.sleep(0.5)
    logger.info("Typed prompt (%d chars): %s…", len(prompt_text), prompt_text[:80])

    submit = page.query_selector('button[aria-label="Submit"]')
    if submit and submit.is_visible() and submit.is_enabled():
        submit.evaluate("el => el.click()")
        logger.info("Submitted via Submit button")
    else:
        page.keyboard.press("Enter")
        logger.info("Submitted via Enter key")
    time.sleep(3)


def _wait_for_new_video(page, before_urls: set, timeout: int = 300) -> Optional[str]:
    """
    Wait for a new video URL to appear (event-driven + DOM polling fallback).
    Returns the video URL string, or None if timed out.
    """
    logger.info("Waiting for video generation (timeout=%ds)…", timeout)
    detected = {"url": None}

    def _on_response(response):
        try:
            url = response.url
            if url in before_urls or "thumbnail" in url:
                return
            ct = response.headers.get("content-type", "")
            is_vid = "video" in ct or url.endswith(".mp4") or ".mp4?" in url
            if is_vid and not detected["url"]:
                detected["url"] = url
                logger.info("Video URL detected via network: %s…", url[:80])
        except Exception:
            pass

    page.on("response", _on_response)
    deadline = time.time() + timeout

    try:
        while time.time() < deadline:
            # Network-detected
            if detected["url"]:
                return detected["url"]

            # DOM polling
            current = _get_all_video_urls(page)
            new_urls = current - before_urls
            if new_urls:
                url = next(iter(new_urls))
                logger.info("Video URL detected via DOM: %s…", url[:80])
                return url

            # Check for "Make video" button
            try:
                btn = page.query_selector('button[aria-label="Make video"]')
                if not btn:
                    btn = page.query_selector('button:has-text("Make video")')
                if btn and btn.is_visible():
                    btn.click()
                    logger.info("Clicked 'Make video' button")
                    time.sleep(3)
            except Exception:
                pass

            # Progress feedback
            try:
                body = (page.inner_text("body") or "")[:400]
                pct = re.search(r"(\d+)%", body)
                if pct:
                    logger.info("Generation progress: %s%%", pct.group(1))
            except Exception:
                pass

            time.sleep(3)
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    return None


def _download_video(page, video_url: str, output_path: Path) -> bool:
    """Download the generated video to output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Method 1: Playwright API request
    try:
        resp = page.request.get(video_url, timeout=60_000)
        data = resp.body()
        ct = resp.headers.get("content-type", "")
        if len(data) > 50_000 and ("video" in ct or "octet" in ct or video_url.endswith(".mp4")):
            output_path.write_bytes(data)
            logger.info("Downloaded via Playwright API: %s (%.1f KB)", output_path.name, len(data) / 1024)
            return True
    except Exception as e:
        logger.debug("Playwright download failed: %s", e)

    # Method 2: requests with browser cookies
    try:
        cookies = page.context.cookies()
        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        ua = page.evaluate("() => navigator.userAgent")
        r = requests.get(
            video_url,
            headers={"Cookie": cookie_str, "User-Agent": ua, "Referer": ARENA_URL},
            timeout=120,
            stream=True,
        )
        if r.status_code == 200:
            data = r.content
            if len(data) > 50_000:
                output_path.write_bytes(data)
                logger.info("Downloaded via requests: %s (%.1f KB)", output_path.name, len(data) / 1024)
                return True
    except Exception as e:
        logger.debug("requests download failed: %s", e)

    # Method 3: curl
    try:
        cookies = page.context.cookies()
        cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
        ua = page.evaluate("() => navigator.userAgent")
        result = subprocess.run(
            ["curl", "-sL", "-o", str(output_path),
             "-H", f"Cookie: {cookie_str}",
             "-H", f"User-Agent: {ua}",
             "-H", f"Referer: {ARENA_URL}",
             "--max-time", "120",
             video_url],
            capture_output=True, timeout=130,
        )
        if result.returncode == 0 and output_path.exists() and output_path.stat().st_size > 50_000:
            logger.info("Downloaded via curl: %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024)
            return True
    except Exception as e:
        logger.debug("curl download failed: %s", e)

    logger.error("All download methods failed for: %s", video_url)
    return False


def generate_video(page, prompt_text: str, output_path: Path, timeout: int = 300) -> bool:
    """
    Navigate to arena.ai/video, submit the prompt, wait for the video,
    download it, and return True on success.
    """
    logger.info("=== Generating video ===")
    logger.info("Prompt: %s", prompt_text[:120])

    # Navigate to /video
    navigate_to_arena(page, ARENA_VIDEO_PATH)
    time.sleep(3)

    if not is_logged_in(page):
        logger.error("Not logged in — cannot generate video")
        return False

    _dismiss_popups(page)
    _select_video_mode(page)
    time.sleep(1)

    before_urls = _get_all_video_urls(page)

    try:
        _fill_and_submit(page, prompt_text)
    except RuntimeError as e:
        logger.error("Prompt submission failed: %s", e)
        # Save debug HTML
        try:
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            (DEBUG_DIR / "arena_generate_fail.html").write_text(page.content())
        except Exception:
            pass
        return False

    video_url = _wait_for_new_video(page, before_urls, timeout=timeout)
    if not video_url:
        body = ""
        try:
            body = (page.inner_text("body") or "")[:300].lower()
        except Exception:
            pass
        if "rate" in body or "limit" in body:
            logger.warning("Rate-limited by Arena AI")
        else:
            logger.warning("Video generation timed out after %ds", timeout)
        return False

    return _download_video(page, video_url, output_path)


# ── Main loop ─────────────────────────────────────────────────────────────────


def parse_args():
    p = argparse.ArgumentParser(
        description="Arena AI end-to-end automation: create account → login → generate video (loop)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--prompt", default="", help="Video prompt text (random built-in prompt if omitted)")
    p.add_argument("--create-accounts", type=int, default=1, metavar="N",
                   help="Number of new Arena accounts to create before starting the loop (default: 1)")
    p.add_argument("--skip-create", action="store_true",
                   help="Skip account creation — use existing saved cookies")
    p.add_argument("--loop", action="store_true",
                   help="Loop video generation indefinitely (Ctrl+C to stop)")
    p.add_argument("--count", type=int, default=1, metavar="N",
                   help="Number of videos to generate per run (default: 1; ignored if --loop)")
    p.add_argument("--no-headless", action="store_true", help="Show browser window (not headless)")
    p.add_argument("--port", type=int, default=CDP_PORT, help=f"CDP port (default: {CDP_PORT})")
    p.add_argument("--timeout", type=int, default=300, help="Video generation timeout seconds (default: 300)")
    p.add_argument("--profile", default="arena_flow_profile",
                   help="Chrome profile directory name (default: arena_flow_profile)")
    return p.parse_args()


def main():
    args = parse_args()

    headless = not args.no_headless
    profile_dir = CREDENTIALS_DIR / "chrome_arena_flow" / args.profile
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)

    prompts = [args.prompt] if args.prompt else DEFAULT_PROMPTS
    mail = TempMailClient()

    logger.info("Arena Flow starting (headless=%s, port=%d)", headless, args.port)

    # ── Launch browser ────────────────────────────────────────────────
    chrome_proc = launch_chrome(profile_dir, port=args.port, headless=headless)
    pw, browser, ctx, page = connect_playwright(args.port)

    created_accounts: list[str] = []

    try:
        # ── Phase 1: Account creation ──────────────────────────────────
        if not args.skip_create and args.create_accounts > 0:
            logger.info("=== Phase 1: Creating %d Arena account(s) ===", args.create_accounts)
            for i in range(args.create_accounts):
                logger.info("Account %d/%d…", i + 1, args.create_accounts)
                name = create_arena_account(page, ctx, mail)
                if name:
                    created_accounts.append(name)
                    logger.info("Created account: %s", name)
                else:
                    logger.warning("Account creation attempt %d/%d failed", i + 1, args.create_accounts)
                # Brief pause between accounts
                if i < args.create_accounts - 1:
                    time.sleep(5)

            if not created_accounts:
                logger.warning("No accounts were created successfully")
        else:
            logger.info("Skipping account creation (--skip-create or --create-accounts=0)")

        # ── Phase 2: Load saved cookies into browser ───────────────────
        logger.info("=== Phase 2: Loading saved account cookies ===")
        saved_account = load_best_account()
        if saved_account:
            logger.info("Using saved account: %s", saved_account["name"])
            ok = apply_cookies(ctx, page, saved_account["cookies"])
            if ok:
                logger.info("Cookies applied — navigating to /video to verify login…")
                navigate_to_arena(page, ARENA_VIDEO_PATH)
                time.sleep(3)
                if not is_logged_in(page):
                    logger.warning("Not logged in after applying cookies — authentication may have expired")
                    dump_page_snapshot(page, "Not logged in with saved cookies")
                else:
                    logger.info("✅ Authenticated with saved cookies")
            else:
                logger.warning("Failed to apply saved cookies")
        else:
            logger.warning("No saved accounts with valid auth cookies found")
            logger.warning("Run without --skip-create to auto-create an account first")

        # ── Phase 3: Video generation loop ────────────────────────────
        if not is_logged_in(page):
            logger.error("Cannot start video generation — not logged in. Exiting.")
            return 1

        logger.info("=== Phase 3: Video generation loop ===")
        prompt_cycle = itertools.cycle(prompts)
        video_count = 0
        fail_count = 0
        max_fails = 5  # stop loop after this many consecutive failures

        def _should_continue() -> bool:
            if args.loop:
                return True
            return video_count < args.count

        while _should_continue():
            prompt_text = next(prompt_cycle) if not args.prompt else args.prompt
            ts = time.strftime("%Y%m%d_%H%M%S")
            output_path = DOWNLOAD_DIR / f"arena_video_{ts}_{video_count + 1:03d}.mp4"

            logger.info("--- Video %d | prompt: %s…", video_count + 1, prompt_text[:60])

            ok = generate_video(page, prompt_text, output_path, timeout=args.timeout)

            if ok:
                video_count += 1
                fail_count = 0
                logger.info("✅ Video %d saved: %s", video_count, output_path)
            else:
                fail_count += 1
                logger.warning("❌ Video generation failed (consecutive failures: %d/%d)", fail_count, max_fails)
                if fail_count >= max_fails:
                    logger.error("Too many consecutive failures — stopping loop")
                    break
                # Brief cooldown before retry
                logger.info("Waiting 30s before retry…")
                time.sleep(30)

            if not args.loop:
                break

        logger.info("=== Arena Flow complete: %d video(s) generated ===", video_count)

    except KeyboardInterrupt:
        logger.info("Interrupted by user (Ctrl+C) — stopping")
    except Exception as e:
        logger.exception("Unexpected error: %s", e)
        try:
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            (DEBUG_DIR / "arena_flow_crash.html").write_text(page.content())
        except Exception:
            pass
        return 1
    finally:
        logger.info("Shutting down browser…")
        try:
            pw.stop()
        except Exception:
            pass
        try:
            chrome_proc.terminate()
            chrome_proc.wait(timeout=8)
        except Exception:
            try:
                chrome_proc.kill()
            except Exception:
                pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
