#!/usr/bin/env python3
"""
test_cookie_injection.py — Terminal test for Arena AI cookie injection.

Tests that saved Arena AI cookies are correctly injected into a browser
and that the login button disappears (indicating a successful session).

Usage:
    # Test injection with existing saved cookies (arena_accounts.json):
    python test_cookie_injection.py

    # Create a new account first, then test injection:
    python test_cookie_injection.py --create-account

    # Visible browser (not headless):
    python test_cookie_injection.py --no-headless

Steps performed:
  1. (Optional) Create a new Arena AI account via temp-mail signup
  2. Load saved cookies from credentials/arena_accounts.json
  3. Launch Chrome and inject cookies into the browser context
  4. Navigate to arena.ai/video
  5. Loop until the login button disappears — confirming success
"""

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent
CREDENTIALS_DIR = PROJECT_ROOT / "credentials"
ARENA_ACCOUNTS_FILE = CREDENTIALS_DIR / "arena_accounts.json"
ARENA_URL = "https://arena.ai"
ARENA_VIDEO_URL = "https://arena.ai/video"
ARENA_AUTH_COOKIE = "arena-auth-prod-v1"

CDP_PORT = 9226  # Dedicated port (avoids conflicts with other scripts)

CHROME_PATHS = [
    "/usr/bin/google-chrome-stable",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]


# ── Chrome helpers ────────────────────────────────────────────────────────────

def _find_chrome():
    for p in CHROME_PATHS:
        if os.path.isfile(p):
            return p
    return None


def _kill_port(port: int):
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


def launch_chrome(profile_dir: Path, port: int = CDP_PORT, headless: bool = True):
    """Launch Chrome with CDP on the given port. Returns the Popen object."""
    chrome = _find_chrome()
    if not chrome:
        sys.exit("ERROR: Chrome/Chromium not found. Install with:\n  sudo apt install -y google-chrome-stable")

    _kill_port(port)
    profile_dir.mkdir(parents=True, exist_ok=True)
    _remove_locks(profile_dir)

    if not headless and not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0.0"

    cmd = [
        chrome,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-setuid-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--disable-infobars",
        "--window-size=1920,1080",
        "--lang=en-US,en",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.append("about:blank")

    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait for CDP ready
    for i in range(30):
        time.sleep(1)
        try:
            resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2)
            if "webSocketDebuggerUrl" in resp.read().decode():
                logger.info("Chrome CDP ready (took %ds)", i + 1)
                return proc
        except Exception:
            pass
    proc.kill()
    sys.exit(f"ERROR: Chrome did not start on port {port}")


def connect_playwright(port: int):
    """Connect Playwright to Chrome CDP. Returns (playwright, browser, ctx, page)."""
    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    return pw, browser, ctx, page


# ── Cookie helpers ────────────────────────────────────────────────────────────

def load_saved_cookies() -> tuple[str, list] | tuple[None, None]:
    """Load the first account with a valid arena-auth-prod-v1 cookie."""
    if not ARENA_ACCOUNTS_FILE.exists():
        return None, None
    try:
        data = json.loads(ARENA_ACCOUNTS_FILE.read_text())
    except Exception as e:
        logger.error("Failed to read %s: %s", ARENA_ACCOUNTS_FILE, e)
        return None, None

    for acc in data.get("accounts", []):
        cookies = acc.get("cookies", [])
        if any(c.get("name") == ARENA_AUTH_COOKIE and c.get("value") for c in cookies):
            return acc["name"], cookies
    return None, None


def sanitize_cookies(cookies: list) -> list:
    """Ensure every cookie dict has the fields Playwright's add_cookies() needs."""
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
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            entry["expires"] = int(expires)
        if "httpOnly" in c:
            entry["httpOnly"] = bool(c["httpOnly"])
        sanitized.append(entry)
    return sanitized


def inject_cookies(ctx, cookies: list) -> int:
    """
    Clear existing cookies and inject the given list one-by-one.
    Returns the number successfully injected.
    """
    ctx.clear_cookies()
    sanitized = sanitize_cookies(cookies)
    injected = 0
    for entry in sanitized:
        try:
            ctx.add_cookies([entry])
            injected += 1
        except Exception as e:
            logger.debug("Skipping cookie %r: %s", entry.get("name"), e)
    return injected


# ── Login detection ───────────────────────────────────────────────────────────

def login_button_visible(page) -> bool:
    """Return True if a Login/Sign-in button is visible on the page."""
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
                return True
    except Exception:
        pass
    return False


def prompt_input_visible(page) -> bool:
    """Return True if the prompt editor (indicating logged-in state) is visible."""
    try:
        for sel in ['[contenteditable="true"]', 'textarea[placeholder*="Describe" i]', 'textarea']:
            el = page.query_selector(sel)
            if el and el.is_visible():
                return True
    except Exception:
        pass
    return False


def wait_for_cloudflare(page, timeout: int = 30):
    try:
        body = (page.inner_text("body") or "")[:500].lower()
    except Exception:
        return
    if "challenge" not in body and "cloudflare" not in body:
        return
    logger.info("Cloudflare detected — waiting up to %ds...", timeout)
    for _ in range(timeout):
        time.sleep(1)
        try:
            b = (page.inner_text("body") or "")[:300].lower()
            if "challenge" not in b and "cloudflare" not in b:
                logger.info("Cloudflare resolved")
                time.sleep(2)
                return
        except Exception:
            continue
    logger.warning("Cloudflare not resolved after %ds", timeout)


def accept_cookie_banner(page):
    """Click cookie consent banners if present."""
    for sel in [
        'button:has-text("Accept all")',
        'button:has-text("Accept All")',
        'button:has-text("Accept Cookies")',
        'button:has-text("Accept cookies")',
        'button:has-text("Accept")',
        'button:has-text("Agree")',
        'button:has-text("Got it")',
        'button:has-text("OK")',
    ]:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click()
                logger.info("Accepted cookie banner: %s", sel)
                time.sleep(0.5)
        except Exception:
            continue


def dump_visible_buttons(page, label: str = ""):
    """Print all visible buttons on the page for debugging."""
    prefix = f"[{label}] " if label else ""
    try:
        buttons = page.evaluate("""() => {
            return [...document.querySelectorAll('button, a[role="button"], [role="button"]')]
                .map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: (el.textContent || '').trim().substring(0, 60),
                        aria: el.getAttribute('aria-label') || '',
                        visible: r.width > 0 && r.height > 0,
                    };
                })
                .filter(b => b.visible);
        }""")
        print(f"\n{prefix}Visible buttons ({len(buttons)}):")
        for b in buttons[:25]:
            print(f"  text={b['text']!r:60s}  aria={b['aria']!r}")
    except Exception as e:
        print(f"{prefix}Could not list buttons: {e}")


# ── Account creation (delegates to arena_flow.py) ────────────────────────────

def create_new_account(page, ctx) -> bool:
    """Create a new Arena AI account via arena_flow.py helpers."""
    try:
        from arena_flow import TempMailClient, create_arena_account
    except ImportError as e:
        logger.error("Cannot import arena_flow: %s", e)
        return False

    mail = TempMailClient()
    name = create_arena_account(page, ctx, mail)
    if name:
        logger.info("Account created: %s", name)
        return True
    logger.error("Account creation failed")
    return False


# ── Main test loop ────────────────────────────────────────────────────────────

def run_injection_test(
    headless: bool = True,
    create_account: bool = False,
    max_retries: int = 5,
    port: int = CDP_PORT,
):
    """
    Main test routine:
      1. Optionally create a new account
      2. Load saved cookies
      3. Inject cookies into a fresh Chrome session
      4. Loop (up to max_retries) until login button disappears
    """
    profile_dir = CREDENTIALS_DIR / "chrome_cookie_test"

    print("\n" + "=" * 70)
    print("  Arena AI Cookie Injection Test")
    print("=" * 70)

    chrome_proc = launch_chrome(profile_dir, port=port, headless=headless)
    pw, browser, ctx, page = connect_playwright(port)

    success = False
    try:
        # ── Step 1: Account creation ──────────────────────────────────
        if create_account:
            print("\n[Step 1] Creating new Arena AI account...")
            ok = create_new_account(page, ctx)
            if not ok:
                print("  ❌ Account creation failed.")
                return False
            print("  ✅ Account created and cookies saved.")

        # ── Step 2: Load saved cookies ────────────────────────────────
        print("\n[Step 2] Loading saved cookies from", ARENA_ACCOUNTS_FILE)
        account_name, cookies = load_saved_cookies()
        if not cookies:
            print("  ❌ No saved cookies found.")
            print("     Run with --create-account first, or save cookies manually.")
            return False

        print(f"  Loaded account '{account_name}' with {len(cookies)} cookie(s)")
        auth_count = sum(1 for c in cookies if c.get("name") == ARENA_AUTH_COOKIE and c.get("value"))
        print(f"  Auth cookies (arena-auth-prod-v1): {auth_count}")
        if auth_count == 0:
            print("  ❌ No valid auth cookie found. Account may be expired.")
            return False

        # ── Step 3: Inject and verify ─────────────────────────────────
        print(f"\n[Step 3] Injecting cookies and verifying login (max {max_retries} attempts)...")

        for attempt in range(1, max_retries + 1):
            print(f"\n  Attempt {attempt}/{max_retries}...")

            injected = inject_cookies(ctx, cookies)
            print(f"  Injected {injected} cookie(s)")

            if injected == 0:
                print("  ⚠️  No cookies injected — check cookie format")
                continue

            # Navigate to the video page
            logger.info("Navigating to %s", ARENA_VIDEO_URL)
            page.goto(ARENA_VIDEO_URL, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)
            wait_for_cloudflare(page)
            accept_cookie_banner(page)
            time.sleep(2)

            print(f"  Current URL: {page.url}")

            login_visible = login_button_visible(page)
            prompt_visible = prompt_input_visible(page)

            dump_visible_buttons(page, f"attempt {attempt}")

            if not login_visible and prompt_visible:
                print(f"\n  ✅ SUCCESS! Login button not visible and prompt input found.")
                print(f"     Cookie injection is working correctly.")
                success = True
                break
            elif not login_visible:
                print(f"\n  ✅ SUCCESS! Login button not visible (session active).")
                success = True
                break
            else:
                print(f"  ❌ Login button still visible — cookies not applied correctly")
                if attempt < max_retries:
                    print(f"  Waiting 5s before retry...")
                    time.sleep(5)

        if not success:
            print(f"\n  ❌ Cookie injection did NOT succeed after {max_retries} attempts.")
            print("     Possible causes:")
            print("       - Cookies are expired — run --create-account to get fresh ones")
            print("       - Domain mismatch in saved cookies")
            print("       - Arena AI session invalidated")

            # Dump final page state for debugging
            try:
                body = (page.inner_text("body") or "")[:600]
                print(f"\n  Page body (first 600 chars):\n{body}")
            except Exception:
                pass

    finally:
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

    return success


def parse_args():
    p = argparse.ArgumentParser(
        description="Test Arena AI cookie injection until login button disappears",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--create-account", action="store_true",
                   help="Create a new Arena AI account first (requires internet)")
    p.add_argument("--no-headless", action="store_true",
                   help="Show browser window instead of headless mode")
    p.add_argument("--retries", type=int, default=5, metavar="N",
                   help="Max number of injection attempts (default: 5)")
    p.add_argument("--port", type=int, default=CDP_PORT,
                   help=f"Chrome CDP port (default: {CDP_PORT})")
    return p.parse_args()


if __name__ == "__main__":
    args = parse_args()
    ok = run_injection_test(
        headless=not args.no_headless,
        create_account=args.create_account,
        max_retries=args.retries,
        port=args.port,
    )
    sys.exit(0 if ok else 1)
