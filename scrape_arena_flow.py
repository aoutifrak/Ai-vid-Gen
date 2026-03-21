"""
scrape_arena_flow.py — Explore the arena.ai /video page UI flow.

Connects to a dedicated Chrome CDP session, creates an account on arena.ai,
verifies the email via a temporary inbox, logs in, navigates to /video,
and attempts to generate a video — logging every element at each step.

Usage:
    python scrape_arena_flow.py
"""

import os
import re
import sys
import time
import json
import random
import string
import logging
import signal
import subprocess
import urllib.request

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

CDP_PORT = 9223
ARENA_URL = "https://arena.ai"
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(PROJECT_ROOT, "credentials", "chrome_arena_profile", "arena_default")

# ── Temp-mail client (mail.tm) ──────────────────────────────────────────────

import requests as _requests


def _mail_request(session, method, path, token="", base="https://api.mail.tm", **kwargs):
    headers = kwargs.pop("headers", {})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = session.request(method, f"{base}{path}", headers=headers, timeout=30, **kwargs)
    if resp.status_code >= 400:
        raise RuntimeError(f"mail.tm {method} {path} failed ({resp.status_code}): {resp.text[:200]}")
    return resp.json() if resp.text else {}


def create_temp_inbox():
    """Create a temporary email inbox via mail.tm."""
    session = _requests.Session()
    session.headers.update({"Accept": "application/json"})

    domains = _mail_request(session, "GET", "/domains?page=1")
    members = domains.get("hydra:member", [])
    if not members:
        raise RuntimeError("No temp-mail domains available")

    domain = members[0]["domain"]
    local = "arena" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    address = f"{local}@{domain}"
    password = "Ar_" + "".join(random.choices(string.ascii_letters + string.digits, k=14))

    _mail_request(session, "POST", "/accounts", json={"address": address, "password": password})
    token_data = _mail_request(session, "POST", "/token", json={"address": address, "password": password})
    token = token_data.get("token", "")
    if not token:
        raise RuntimeError("Failed to get temp-mail auth token")

    logger.info("Created temp inbox: %s", address)
    return session, address, password, token


def wait_for_verification(session, token, timeout_s=240, poll_s=5):
    """Poll inbox for a 6-digit OTP code or a verification link."""
    code_re = re.compile(r"\b(\d{6})\b")
    link_re = re.compile(r"https?://[^\s\"'<>]+(?:verify|confirm|activate)[^\s\"'<>]*", re.I)
    deadline = time.time() + timeout_s
    seen_ids = set()

    while time.time() < deadline:
        data = _mail_request(session, "GET", "/messages?page=1", token=token)
        messages = data.get("hydra:member", [])
        for msg in messages:
            msg_id = msg.get("id")
            if not msg_id or msg_id in seen_ids:
                continue
            seen_ids.add(msg_id)
            full = _mail_request(session, "GET", f"/messages/{msg_id}", token=token)
            text = " ".join([
                str(full.get("subject", "")),
                str(full.get("intro", "")),
                str(full.get("text", "")),
                str(full.get("html", "")),
            ])
            code_match = code_re.search(text)
            if code_match:
                logger.info("Found OTP code in email")
                return {"type": "code", "value": code_match.group(1)}
            link_match = link_re.search(text)
            if link_match:
                logger.info("Found verification link in email")
                return {"type": "link", "value": link_match.group(0)}
        time.sleep(poll_s)

    return None


# ── Page dump helper ─────────────────────────────────────────────────────────

def dump_page_elements(page, label=""):
    print(f"\n{'='*80}")
    print(f"  PAGE DUMP: {label}")
    print(f"  URL: {page.url}")
    print(f"{'='*80}")

    try:
        body_text = (page.inner_text("body") or "")[:2000]
        print(f"\n  BODY TEXT (first 2000 chars):\n{body_text}")
    except Exception as e:
        print(f"\n  BODY TEXT: <error: {e}>")

    try:
        html = page.evaluate(
            "() => document.body ? document.body.innerHTML.substring(0, 3000) : '<no body>'"
        )
        print(f"\n  RAW HTML (first 3000 chars):\n{html}")
    except Exception as e:
        print(f"\n  RAW HTML: <error: {e}>")

    buttons = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('button, [role="button"], a[role="button"]').forEach(el => {
            const rect = el.getBoundingClientRect();
            results.push({
                tag: el.tagName,
                text: (el.textContent || '').trim().substring(0, 100),
                ariaLabel: el.getAttribute('aria-label') || '',
                className: (el.className || '').toString().substring(0, 80),
                visible: rect.width > 0 && rect.height > 0,
                disabled: el.disabled || false,
                id: el.id || '',
                dataTestId: el.getAttribute('data-testid') || '',
                type: el.type || '',
            });
        });
        return results;
    }""")
    print(f"\n  BUTTONS ({len(buttons)} total):")
    for b in buttons:
        vis = "✓" if b['visible'] else "✗"
        dis = " [DISABLED]" if b['disabled'] else ""
        print(f"    [{vis}]{dis} <{b['tag']}> text={b['text']!r} aria={b['ariaLabel']!r} id={b['id']!r}")

    inputs = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('input, textarea, [contenteditable="true"]').forEach(el => {
            const rect = el.getBoundingClientRect();
            results.push({
                tag: el.tagName,
                type: el.type || '',
                placeholder: el.placeholder || '',
                ariaLabel: el.getAttribute('aria-label') || '',
                contentEditable: el.contentEditable,
                visible: rect.width > 0 && rect.height > 0,
                name: el.name || '',
                id: el.id || '',
            });
        });
        return results;
    }""")
    print(f"\n  INPUTS ({len(inputs)} total):")
    for inp in inputs:
        vis = "✓" if inp['visible'] else "✗"
        print(f"    [{vis}] <{inp['tag']}> type={inp['type']!r} name={inp['name']!r} placeholder={inp['placeholder']!r} id={inp['id']!r}")

    links = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('a').forEach(el => {
            const text = (el.textContent || '').trim();
            if (text.length > 0 && text.length < 60) {
                const rect = el.getBoundingClientRect();
                results.push({
                    text: text,
                    href: (el.href || '').substring(0, 120),
                    visible: rect.width > 0 && rect.height > 0,
                });
            }
        });
        return results;
    }""")
    print(f"\n  LINKS ({len(links)} total):")
    for lnk in links:
        vis = "✓" if lnk['visible'] else "✗"
        print(f"    [{vis}] {lnk['text']!r} -> {lnk['href']!r}")

    videos = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('video').forEach(v => {
            results.push({ src: v.src || v.currentSrc || '', poster: v.poster || '' });
        });
        return results;
    }""")
    if videos:
        print(f"\n  VIDEO ELEMENTS ({len(videos)} total):")
        for v in videos:
            print(f"    src={v['src'][:100]!r}")

    print(f"\n{'='*80}\n")


# ── Arena signup helpers ──────────────────────────────────────────────────────

def _click_first_visible(page, selectors, label="button"):
    for sel in selectors:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.click()
                logger.info("Clicked %s via selector: %s", label, sel)
                return True
        except Exception:
            continue
    return False


def open_signup(page):
    """Click the sign-up / create account button on arena.ai."""
    logger.info("Looking for Sign Up / Create Account button...")
    result = _click_first_visible(page, [
        'button:has-text("Sign up")',
        'a:has-text("Sign up")',
        'button:has-text("Create account")',
        'a:has-text("Create account")',
        'button:has-text("Get started")',
        'a:has-text("Get started")',
        '[role="button"]:has-text("Sign up")',
        'button:has-text("Register")',
        'a:has-text("Register")',
    ], "signup button")
    if result:
        time.sleep(1.5)
    return result


def fill_signup_form(page, email, password):
    """Fill in the arena.ai signup form."""
    logger.info("Filling signup form for %s", email)

    def _fill(selectors, value, field_name):
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.fill(value)
                    logger.info("Filled %s field", field_name)
                    return True
            except Exception:
                continue
        return False

    email_ok = _fill([
        'input[type="email"]',
        'input[name="email"]',
        'input[autocomplete="email"]',
        'input[placeholder*="email" i]',
        'input[placeholder*="mail" i]',
    ], email, "email")

    password_ok = _fill([
        'input[type="password"]',
        'input[name="password"]',
        'input[autocomplete="new-password"]',
        'input[placeholder*="password" i]',
    ], password, "password")

    if not (email_ok and password_ok):
        logger.warning("Could not fill email_ok=%s password_ok=%s", email_ok, password_ok)
        return False

    time.sleep(0.5)
    submitted = _click_first_visible(page, [
        'button[type="submit"]',
        'button:has-text("Continue")',
        'button:has-text("Sign up")',
        'button:has-text("Create")',
        'button:has-text("Register")',
        'button:has-text("Next")',
    ], "submit button")

    if not submitted:
        try:
            page.keyboard.press("Enter")
            submitted = True
        except Exception:
            pass

    if submitted:
        time.sleep(2)
    return submitted


def submit_verification_code(page, code):
    """Enter the OTP verification code on arena.ai."""
    logger.info("Submitting verification code: %s", code)

    # Split OTP inputs (one char each)
    try:
        otp_inputs = page.query_selector_all('input[inputmode="numeric"], input[autocomplete="one-time-code"]')
        if len(otp_inputs) >= len(code):
            for i, ch in enumerate(code[:len(otp_inputs)]):
                otp_inputs[i].fill(ch)
            time.sleep(0.5)
            _click_first_visible(page, [
                'button[type="submit"]',
                'button:has-text("Verify")',
                'button:has-text("Confirm")',
                'button:has-text("Continue")',
            ], "verify button")
            time.sleep(2)
            return
    except Exception:
        pass

    # Single code input
    filled = False
    for sel in [
        'input[name*="code" i]',
        'input[placeholder*="code" i]',
        'input[placeholder*="otp" i]',
        'input[autocomplete="one-time-code"]',
        'input[type="text"]',
    ]:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(code)
                filled = True
                break
        except Exception:
            continue

    if not filled:
        logger.warning("Could not find code input field")

    _click_first_visible(page, [
        'button[type="submit"]',
        'button:has-text("Verify")',
        'button:has-text("Confirm")',
        'button:has-text("Continue")',
    ], "verify button")
    time.sleep(2)


def open_verification_link(page, link):
    """Navigate to a verification link."""
    logger.info("Opening verification link: %s", link[:80])
    page.goto(link, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(3)


def do_login(page, email, password):
    """Perform arena.ai login with email/password."""
    logger.info("Logging in as %s", email)
    # Navigate to login page
    for login_url in [f"{ARENA_URL}/login", f"{ARENA_URL}/signin", ARENA_URL]:
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=30_000)
            time.sleep(2)
            body = (page.inner_text("body") or "").lower()
            if "sign in" in body or "log in" in body or "email" in body or "password" in body:
                break
        except Exception:
            continue

    def _fill(selectors, value, field_name):
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.fill(value)
                    logger.info("Filled %s", field_name)
                    return True
            except Exception:
                continue
        return False

    _fill(['input[type="email"]', 'input[name="email"]', 'input[placeholder*="email" i]'], email, "login email")
    _fill(['input[type="password"]', 'input[name="password"]', 'input[placeholder*="password" i]'], password, "login password")

    _click_first_visible(page, [
        'button[type="submit"]',
        'button:has-text("Sign in")',
        'button:has-text("Log in")',
        'button:has-text("Continue")',
    ], "login submit")
    time.sleep(3)


def is_logged_in(page):
    """Check if we are authenticated on arena.ai."""
    url = (page.url or "").lower()
    if any(k in url for k in ["/login", "/signin", "/auth/", "/register", "/signup"]):
        return False

    # Try visiting /video — logged-in users should see the prompt editor
    try:
        page.goto(f"{ARENA_URL}/video", wait_until="domcontentloaded", timeout=30_000)
        time.sleep(2)
        body = (page.inner_text("body") or "").lower()
        if "log in" in body or "sign in" in body or "create account" in body:
            return False
        return True
    except Exception:
        return False


def generate_video(page, prompt_text="A golden sunset over the ocean"):
    """Attempt to type a prompt and generate a video on arena.ai /video."""
    logger.info("Attempting video generation with prompt: %s", prompt_text)

    # Ensure we're on /video
    video_url = f"{ARENA_URL}/video"
    if "/video" not in page.url:
        page.goto(video_url, wait_until="domcontentloaded", timeout=30_000)
        time.sleep(3)

    dump_page_elements(page, "Before prompt input")

    # Find prompt input
    prompt_input = None
    for sel in [
        '[contenteditable="true"]',
        'textarea[placeholder*="prompt" i]',
        'textarea[placeholder*="describe" i]',
        'input[placeholder*="prompt" i]',
        'input[placeholder*="describe" i]',
        'textarea',
    ]:
        try:
            el = page.query_selector(sel)
            if el and el.is_visible():
                prompt_input = el
                logger.info("Found prompt input: %s", sel)
                break
        except Exception:
            continue

    if not prompt_input:
        logger.error("Could not find prompt input on /video page")
        return False

    prompt_input.evaluate("el => { el.scrollIntoView({block:'center'}); el.focus(); }")
    time.sleep(0.3)
    page.keyboard.press("Control+a")
    time.sleep(0.1)
    page.keyboard.press("Backspace")
    time.sleep(0.2)
    page.keyboard.type(prompt_text, delay=10)
    time.sleep(1)

    dump_page_elements(page, "After typing prompt")

    # Submit
    submitted = _click_first_visible(page, [
        'button[aria-label="Submit"]',
        'button[type="submit"]',
        'button:has-text("Generate")',
        'button:has-text("Create")',
        'button:has-text("Make")',
    ], "submit/generate")
    if not submitted:
        page.keyboard.press("Enter")
    time.sleep(3)

    dump_page_elements(page, "2s after submit")

    # Poll for video
    for t in range(1, 25):
        time.sleep(5)
        elapsed = 2 + t * 5
        logger.info("Polling at %ds after submit...", elapsed)
        dump_page_elements(page, f"{elapsed}s after submit")

        videos = page.query_selector_all("video")
        if videos:
            logger.info("*** VIDEO ELEMENT FOUND at %ds! ***", elapsed)
            for v in videos:
                src = v.evaluate("el => el.src || el.currentSrc || ''")
                logger.info("    src=%s", src[:120])
            return True

        # Check for "Make video" button
        make_clicked = _click_first_visible(page, [
            'button[aria-label="Make video"]',
            'button:has-text("Make video")',
            'button:has-text("Generate video")',
        ], "make video")
        if make_clicked:
            logger.info("Clicked 'Make video' button")
            time.sleep(3)

    logger.warning("No video detected after polling")
    return False


# ── Chrome launch helpers ─────────────────────────────────────────────────────

def _find_chrome():
    for p in [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/snap/bin/chromium",
    ]:
        if os.path.isfile(p):
            return p
    return None


def _kill_cdp_port(port):
    try:
        result = subprocess.run(["lsof", "-ti", f":{port}"], capture_output=True, text=True, timeout=5)
        for pid in result.stdout.strip().split("\n"):
            pid = pid.strip()
            if pid and pid.isdigit():
                os.kill(int(pid), signal.SIGTERM)
        if result.stdout.strip():
            time.sleep(2)
    except Exception:
        pass


def _remove_locks(profile_dir):
    from pathlib import Path
    p = Path(profile_dir)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = p / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass


def launch_chrome(profile_dir, cdp_port):
    """Launch Chrome with a dedicated arena profile."""
    chrome = _find_chrome()
    if not chrome:
        raise RuntimeError("Chrome not found — install google-chrome-stable")

    os.makedirs(profile_dir, exist_ok=True)
    _kill_cdp_port(cdp_port)
    _remove_locks(profile_dir)

    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0.0"

    cmd = [
        chrome,
        f"--remote-debugging-port={cdp_port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--disable-infobars",
        "--window-size=1920,1080",
        "--headless=new",
        "about:blank",
    ]
    logger.info("Launching Chrome on CDP port %d ...", cdp_port)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    for i in range(30):
        time.sleep(1)
        try:
            resp = urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/version", timeout=2)
            if "webSocketDebuggerUrl" in resp.read().decode():
                logger.info("Chrome CDP ready (took %ds)", i + 1)
                return proc
        except Exception:
            pass

    proc.kill()
    raise RuntimeError(f"Chrome did not start on port {cdp_port}")


# ── Main flow ─────────────────────────────────────────────────────────────────

def main():
    from playwright.sync_api import sync_playwright

    chrome_proc = launch_chrome(PROFILE_DIR, CDP_PORT)
    pw = sync_playwright().start()

    try:
        cdp_url = f"http://127.0.0.1:{CDP_PORT}"
        logger.info("Connecting to Chrome CDP at %s ...", cdp_url)
        browser = pw.chromium.connect_over_cdp(cdp_url)
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        # ── Step 1: Create temp inbox ──
        logger.info("=== STEP 1: Create temp email inbox ===")
        try:
            mail_session, email, mail_password, mail_token = create_temp_inbox()
        except Exception as e:
            logger.error("Temp mail creation failed: %s", e)
            sys.exit(1)

        signup_password = "Arena_" + "".join(random.choices(string.ascii_letters + string.digits, k=16))
        logger.info("Will register with email=%s", email)

        # ── Step 2: Navigate to arena.ai ──
        logger.info("=== STEP 2: Navigate to arena.ai ===")
        ctx.clear_cookies()
        page.goto(ARENA_URL, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(3)
        dump_page_elements(page, "arena.ai home page")

        # ── Step 3: Open signup form ──
        logger.info("=== STEP 3: Open signup form ===")
        if not open_signup(page):
            logger.warning("Could not find signup button — dumping page and trying direct login URL")
            dump_page_elements(page, "No signup button found")
            # Try navigating directly to a signup/register URL
            for signup_path in ["/signup", "/register", "/auth/signup"]:
                try:
                    page.goto(f"{ARENA_URL}{signup_path}", wait_until="domcontentloaded", timeout=20_000)
                    time.sleep(2)
                    body = (page.inner_text("body") or "").lower()
                    if "email" in body or "password" in body:
                        logger.info("Reached signup page via direct URL: %s%s", ARENA_URL, signup_path)
                        break
                except Exception:
                    continue

        dump_page_elements(page, "After opening signup form")

        # ── Step 4: Fill signup form ──
        logger.info("=== STEP 4: Fill signup form ===")
        filled = fill_signup_form(page, email, signup_password)
        logger.info("Form fill result: %s", filled)
        dump_page_elements(page, "After filling signup form")

        # ── Step 5: Wait for email verification ──
        logger.info("=== STEP 5: Wait for email verification (up to 4 min) ===")
        verification = wait_for_verification(mail_session, mail_token, timeout_s=240, poll_s=5)

        if not verification:
            logger.warning("No verification email received — trying to proceed anyway")
        elif verification["type"] == "code":
            logger.info("=== STEP 5a: Submit OTP code: %s ===", verification["value"])
            submit_verification_code(page, verification["value"])
            dump_page_elements(page, "After OTP submission")
        else:
            logger.info("=== STEP 5b: Open verification link ===")
            open_verification_link(page, verification["value"])
            dump_page_elements(page, "After verification link")

        time.sleep(3)

        # ── Step 6: Check if logged in ──
        logger.info("=== STEP 6: Check login state ===")
        logged_in = is_logged_in(page)
        logger.info("Logged in after signup: %s", logged_in)

        if not logged_in:
            logger.info("=== STEP 6b: Attempting explicit login ===")
            do_login(page, email, signup_password)
            logged_in = is_logged_in(page)
            logger.info("Logged in after explicit login: %s", logged_in)

        if not logged_in:
            logger.error("Could not log in — aborting video generation test")
            dump_page_elements(page, "Final state — not logged in")
            return

        # ── Step 7: Navigate to /video ──
        logger.info("=== STEP 7: Navigate to arena.ai/video ===")
        page.goto(f"{ARENA_URL}/video", wait_until="domcontentloaded", timeout=30_000)
        time.sleep(3)
        dump_page_elements(page, "arena.ai/video page")

        # Confirm we're on /video
        current_url = page.url
        logger.info("Current URL: %s", current_url)
        if "/video" not in current_url:
            logger.warning("Not on /video — may be redirected. URL: %s", current_url)

        # ── Step 8: Generate a video ──
        logger.info("=== STEP 8: Generate video ===")
        success = generate_video(page, "A cat walking on the moon in cinematic style")
        logger.info("Video generation result: %s", "SUCCESS" if success else "FAILED")

    finally:
        pw.stop()
        try:
            chrome_proc.terminate()
            chrome_proc.wait(timeout=5)
        except Exception:
            try:
                chrome_proc.kill()
            except Exception:
                pass
        logger.info("Done.")


if __name__ == "__main__":
    main()
