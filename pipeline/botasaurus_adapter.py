"""Botasaurus integration for Arena automation.

Provides browser-based flows for the full Arena pipeline:
  - Account creation (signup form + email verification + set password)
  - Login with email/password (fresh session cookies)
  - reCAPTCHA Enterprise token generation
  - Video prompt submission (recaptcha + API call in one browser session)

Uses botasaurus @browser decorator with Cloudflare bypass.
"""

from __future__ import annotations

import json
import logging
import random
import re
import string
import time
from typing import Optional

from pipeline.arena_account_manager import ARENA_URL, MAIL_TM_BASE

logger = logging.getLogger(__name__)

RECAPTCHA_SITE_KEY = "6Led_uYrAAAAAKjxDIF58fgFtX3t8loNAK85bW9I"


def _generate_arena_password() -> str:
    upper = random.choice(string.ascii_uppercase)
    lower = random.choice(string.ascii_lowercase)
    symbol = random.choice("!@#$%&*")
    rest = "".join(random.choices(string.ascii_letters + string.digits, k=9))
    pw = upper + lower + symbol + rest
    pw_list = list(pw)
    random.shuffle(pw_list)
    return "".join(pw_list)


# ---------------------------------------------------------------------------
# Helper: dismiss cookie consent banner
# ---------------------------------------------------------------------------

_ACCEPT_COOKIES_JS = """
(function() {
    const selectors = [
        'button[id*="accept"]', 'button[id*="cookie"]', 'button[id*="consent"]',
        'a[id*="accept"]', '[class*="cookie"] button', '[class*="consent"] button',
        '[data-testid*="accept"]', '[data-testid*="cookie"]',
    ];
    for (const sel of selectors) {
        for (const el of document.querySelectorAll(sel)) {
            if (el.offsetParent !== null) { el.click(); return 'clicked:' + sel; }
        }
    }
    // Fallback: find by button text
    for (const b of document.querySelectorAll('button, a')) {
        const t = b.textContent.trim().toLowerCase();
        if ((t.includes('accept') || t === 'ok' || t === 'got it' || t === 'agree')
            && (t.includes('cookie') || t.includes('consent') || t.length < 30)
            && b.offsetParent !== null) {
            b.click();
            return 'clicked:text=' + t;
        }
    }
    return 'none';
})()
"""


def _accept_cookies(driver):
    """Try to dismiss any cookie consent banner on the current page."""
    try:
        result = driver.run_js(_ACCEPT_COOKIES_JS)
        if result and result != "none":
            logger.info("Cookie banner dismissed: %s", result)
            driver.sleep(1)
    except Exception:
        pass


def _js_type(driver, selector: str, text: str):
    """Clear an input field then type text using real key simulation."""
    driver.clear(selector)
    driver.type(selector, text)


def _js_set_input(driver, selector: str, text: str):
    """Set input value via JS native setter — works with React without clicking.

    Uses HTMLInputElement.prototype.value native setter to bypass React's
    synthetic event layer, then dispatches input/change events so React
    picks up the new value.  This avoids the click-based focus issues
    that cause driver.type() to target the wrong field.
    """
    result = driver.run_js("""
        const el = document.querySelector(args.sel);
        if (!el) return 'not_found';
        el.focus();
        // Use the correct prototype based on element type
        const proto = el.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        nativeSetter.call(el, args.text);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return 'ok';
    """, {"sel": selector, "text": text})
    if result != 'ok':
        logger.warning("_js_set_input(%s): %s — falling back to _js_type", selector, result)
        _js_type(driver, selector, text)


# ---------------------------------------------------------------------------
# Helper: create a mail.tm inbox via REST API
# ---------------------------------------------------------------------------

def _create_mailtm_inbox():
    """Create a temporary mail.tm inbox. Returns (email, mail_password, mail_token, domain) or None."""
    import requests as std_requests

    mail_s = std_requests.Session()
    mail_s.headers.update({"Accept": "application/json"})

    domains_resp = mail_s.get(f"{MAIL_TM_BASE}/domains?page=1", timeout=30)
    domains = domains_resp.json()
    if isinstance(domains, dict):
        domains = domains.get("hydra:member", [])
    if not domains:
        logger.error("mail.tm: no domains available")
        return None
    domain = domains[0]["domain"] if isinstance(domains[0], dict) else str(domains[0])

    local = "arena" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    email = f"{local}@{domain}"
    mail_password = "Ar_" + "".join(random.choices(string.ascii_letters + string.digits, k=14))

    mail_s.post(f"{MAIL_TM_BASE}/accounts", json={"address": email, "password": mail_password}, timeout=30)
    tok_resp = mail_s.post(f"{MAIL_TM_BASE}/token", json={"address": email, "password": mail_password}, timeout=30)
    mail_token = tok_resp.json().get("token", "")
    if not mail_token:
        logger.error("mail.tm: failed to get auth token for %s", email)
        return None

    logger.info("mail.tm inbox created: %s", email)
    return email, mail_password, mail_token, domain


def _poll_verification_link(mail_token: str, timeout_secs: int = 120) -> Optional[str]:
    """Poll mail.tm for an Arena verification link. Returns the link or None."""
    import requests as _req

    deadline = time.time() + timeout_secs
    while time.time() < deadline:
        try:
            resp = _req.get(
                f"{MAIL_TM_BASE}/messages?page=1",
                headers={"Authorization": f"Bearer {mail_token}", "Accept": "application/json"},
                timeout=15,
            )
            msgs = resp.json()
            if isinstance(msgs, dict):
                msgs = msgs.get("hydra:member", [])
            for msg in msgs:
                mid = str(msg.get("id", ""))
                if not mid:
                    continue
                full = _req.get(
                    f"{MAIL_TM_BASE}/messages/{mid}",
                    headers={"Authorization": f"Bearer {mail_token}", "Accept": "application/json"},
                    timeout=15,
                ).json()
                # html can be a list or a string
                html_field = full.get("html", "")
                if isinstance(html_field, list):
                    html_field = html_field[0] if html_field else ""
                text_field = full.get("text", "")
                if isinstance(text_field, list):
                    text_field = text_field[0] if text_field else ""
                body = html_field or text_field or ""
                links = re.findall(r'https?://[^\s"<>]+', body)
                for link in links:
                    if "arena.ai" in link and ("callback" in link or "verify" in link or "magic" in link or "token" in link):
                        return link.replace("&amp;", "&")
                for link in links:
                    if "arena.ai" in link and link != ARENA_URL and "/video" not in link:
                        return link.replace("&amp;", "&")
        except Exception as exc:
            logger.debug("mail.tm poll error: %s", exc)
        time.sleep(3)
    return None


# ---------------------------------------------------------------------------
# 1. Account creation via botasaurus browser
# ---------------------------------------------------------------------------

MAX_EMAIL_RETRIES = 5


def botasaurus_create_account() -> Optional[dict]:
    """Create a new Arena account using botasaurus browser.

    9-step flow with retry logic:
      1. Open Arena website
      2. Accept cookies
      3. Navigate to Login/Signup
      4. Generate temp email (mail.tm)
      5. Enter email → if password field appears (email already used) → new email & retry
      6. Complete signup form (fill name)
      7. Poll mail.tm for verification email, open link
      8. Set password
      9. Save credentials {email, password, cookies}
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return None

    # Pre-generate password
    arena_password = _generate_arena_password()

    @browser(
        headless=False,
        reuse_driver=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _signup_task(driver: Driver, data):
        password = data["password"]

        # ── Step 1: Open Arena ──
        logger.info("Step 1: Opening Arena...")
        driver.google_get(f"{ARENA_URL}/video", bypass_cloudflare=True)
        driver.sleep(3)

        # ── Step 2: Accept cookies ──
        logger.info("Step 2: Accepting cookies...")
        _accept_cookies(driver)
        driver.sleep(1)

        # ── Step 3: Navigate to Login/Signup ──
        logger.info("Step 3: Clicking Login...")
        driver.run_js("""
            const btns = document.querySelectorAll('button, a');
            for (const b of btns) {
                const t = b.textContent.trim();
                if (t === 'Login' || t === 'Sign in' || t === 'Log in') {
                    b.click();
                    return true;
                }
            }
            return false;
        """)
        driver.sleep(3)
        _accept_cookies(driver)

        # ── Step 4 & 5: Generate temp email and enter it (with retry) ──
        used_email = None
        mail_token = None

        for attempt in range(1, MAX_EMAIL_RETRIES + 1):
            logger.info("Step 4: Generating temp email (attempt %d/%d)...", attempt, MAX_EMAIL_RETRIES)
            inbox = _create_mailtm_inbox()
            if not inbox:
                return {"error": "Failed to create mail.tm inbox"}
            used_email, _mail_pw, mail_token, _domain = inbox

            logger.info("Step 5: Entering email %s ...", used_email)

            # Type email into the visible email input (React-compatible)
            _js_set_input(driver, 'input[type="email"]', used_email)
            driver.sleep(1)

            # Click "Continue with email"
            driver.run_js("""
                const btns = document.querySelectorAll('button');
                for (const b of btns) {
                    const text = b.textContent.trim().toLowerCase();
                    if (text.includes('continue') && text.includes('email')) {
                        b.click();
                        return true;
                    }
                }
                return false;
            """)
            driver.sleep(3)

            # ── RETRY CHECK: if password field appears → email already used ──
            has_password = driver.run_js("""
                const pw = document.querySelector('input[type="password"], input[name="password"]');
                return !!(pw && pw.offsetParent !== null);
            """)

            if has_password:
                logger.warning("Password field detected — email %s already used. Retrying with new email...", used_email)
                # Go back to the email input state
                driver.run_js("""
                    // Try clicking a back button or re-opening the login modal
                    const backs = document.querySelectorAll('button[aria-label="Back"], button[aria-label="back"], [data-testid="back"]');
                    for (const b of backs) { if (b.offsetParent !== null) { b.click(); return 'back'; } }
                    // Fallback: look for back arrow or similar
                    const allBtns = document.querySelectorAll('button');
                    for (const b of allBtns) {
                        const t = b.textContent.trim().toLowerCase();
                        if (t === 'back' || t === '←' || t === '‹') { b.click(); return 'back-text'; }
                    }
                    return 'none';
                """)
                driver.sleep(2)

                # If no back button worked, try to re-open the login modal
                back_result = driver.run_js("""
                    const emailInput = document.querySelector('input[type="email"], input[name="email"]');
                    return !!(emailInput && emailInput.offsetParent !== null);
                """)
                if not back_result:
                    # Re-navigate and re-open login
                    driver.get(f"{ARENA_URL}/video")
                    driver.sleep(3)
                    _accept_cookies(driver)
                    driver.run_js("""
                        const btns = document.querySelectorAll('button, a');
                        for (const b of btns) {
                            const t = b.textContent.trim();
                            if (t === 'Login' || t === 'Sign in' || t === 'Log in') {
                                b.click();
                                return true;
                            }
                        }
                        return false;
                    """)
                    driver.sleep(3)
                    _accept_cookies(driver)

                continue  # Retry with new email

            # No password field → email is fresh → proceed to signup
            logger.info("No password field — email is new, proceeding with signup.")
            break
        else:
            return {"error": f"All {MAX_EMAIL_RETRIES} email attempts had conflicts"}

        # ── Step 6: Complete signup form ──
        logger.info("Step 6: Filling signup form...")
        driver.sleep(1)  # let React settle after "Continue with email"

        # Fill name field if present (use React-compatible setter)
        name_sel = driver.run_js("""
            const selectors = [
                'input[name="fullName"]', 'input[name="name"]', 'input[name="firstName"]',
                'input[placeholder*="First"]', 'input[placeholder*="Name"]'
            ];
            for (const s of selectors) {
                const el = document.querySelector(s);
                if (el && el.offsetParent !== null) return s;
            }
            return '';
        """)
        if name_sel:
            logger.info("Step 6: Found name field (%s) — filling...", name_sel)
            _js_set_input(driver, name_sel, "Arena User")
            driver.sleep(0.5)
        else:
            logger.warning("Step 6: No name field found on signup form — skipping name entry")

        # Click "Create Account" / "Sign Up"
        create_result = driver.run_js("""
            const btns = document.querySelectorAll('button');
            for (const b of btns) {
                const text = b.textContent.trim().toLowerCase();
                if (text.includes('create account') || text.includes('sign up') || text === 'continue') {
                    b.click();
                    return text;
                }
            }
            return '';
        """)
        if create_result:
            logger.info("Step 6: Clicked '%s' button", create_result)
        else:
            logger.warning("Step 6: No Create Account / Sign Up button found!")
        driver.sleep(4)

        logger.info("Signup form submitted. Waiting for verification email...")

        # ── Step 7: Email verification ──
        logger.info("Step 7: Polling for verification email...")
        verification_link = _poll_verification_link(mail_token, timeout_secs=120)

        if not verification_link:
            return {"error": "No verification email received within 120s"}

        logger.info("Verification link found, opening in browser...")
        driver.get(verification_link)
        driver.sleep(5)
        _accept_cookies(driver)

        current_url = driver.run_js("return window.location.href;")
        logger.info("After verification, URL: %s", current_url)

        # ── Step 8: Set password ──
        logger.info("Step 8: Setting password...")

        # Wait for password page to load (it may redirect)
        pw_ready = False
        for _ in range(10):
            pw_ready = driver.run_js("""
                const pw = document.querySelector('input[type="password"], input[name="password"]');
                return !!(pw && pw.offsetParent !== null);
            """)
            if pw_ready:
                break
            driver.sleep(1)

        if pw_ready:
            # Use real keystrokes for password fields so React form validation registers them
            logger.info("Step 8: Typing password into fields...")
            _js_type(driver, 'input[name="password"]', password)
            driver.sleep(0.5)

            # Confirm password field
            has_confirm = driver.run_js("""
                const cpw = document.querySelector('input[name="confirmPassword"]');
                return !!(cpw && cpw.offsetParent !== null);
            """)
            if has_confirm:
                logger.info("Step 8: Typing confirm password...")
                _js_type(driver, 'input[name="confirmPassword"]', password)
                driver.sleep(0.5)

            # Click Finish / Submit
            finish_result = driver.run_js("""
                const btns = document.querySelectorAll('button[type="submit"], button');
                for (const b of btns) {
                    const text = b.textContent.trim().toLowerCase();
                    if (text === 'finish' || text === 'submit' || text === 'set password'
                        || text === 'continue' || text === 'save'
                        || text === 'create password') {
                        b.click();
                        return text;
                    }
                }
                return '';
            """)
            if finish_result:
                logger.info("Step 8: Clicked '%s' button", finish_result)
            else:
                # Fallback: submit the form directly
                logger.warning("Step 8: No Finish button found — submitting form directly...")
                driver.run_js("""
                    const form = document.querySelector('input[name="password"]')?.closest('form');
                    if (form) { form.requestSubmit(); return 'form-submit'; }
                    return 'no-form';
                """)
            driver.sleep(5)
            logger.info("Password set successfully.")
        else:
            logger.warning("No password field found after verification — may already be set.")

        # ── Step 9: Extract cookies ──
        cookies_raw = driver.run_js("return document.cookie;")
        browser_cookies = []
        if cookies_raw:
            for part in cookies_raw.split(";"):
                part = part.strip()
                if "=" in part:
                    name, value = part.split("=", 1)
                    browser_cookies.append({
                        "name": name.strip(),
                        "value": value.strip(),
                        "domain": ".arena.ai",
                        "path": "/",
                    })

        final_url = driver.run_js("return window.location.href;")
        logger.info("Final URL: %s  |  Cookies: %d", final_url, len(browser_cookies))

        return {
            "email": used_email,
            "cookies": browser_cookies,
            "url": final_url,
        }

    # ── Run the browser task ──
    try:
        signup_result = _signup_task({"password": arena_password})
    except Exception as e:
        logger.error("Botasaurus signup failed: %s", e)
        return None
    finally:
        try:
            _signup_task.close()
        except Exception:
            pass

    if isinstance(signup_result, dict) and signup_result.get("error"):
        logger.error("Signup error: %s", signup_result["error"])
        return None

    final_email = signup_result.get("email") if isinstance(signup_result, dict) else None
    result = {
        "email": final_email or "unknown",
        "password": arena_password,
        "platform": "arena",
        "cookies": signup_result.get("cookies", []) if isinstance(signup_result, dict) else [],
    }

    logger.info("Account created via botasaurus: %s", result["email"])
    return result


# ---------------------------------------------------------------------------
# 2. Login via botasaurus browser → returns fresh cookies
# ---------------------------------------------------------------------------

def botasaurus_login(email: str, password: str) -> Optional[list[dict]]:
    """Login to Arena using botasaurus browser. Returns cookie list."""
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return None

    @browser(
        headless=False,
        reuse_driver=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _login_task(driver: Driver, data):
        driver.google_get(f"{ARENA_URL}/video", bypass_cloudflare=True)
        driver.sleep(3)
        _accept_cookies(driver)

        # Click Login button
        driver.run_js("""
            const btns = document.querySelectorAll('button, a');
            for (const b of btns) {
                if (b.textContent.trim() === 'Login' || b.textContent.trim() === 'Sign in') {
                    b.click();
                    return true;
                }
            }
            return false;
        """)
        driver.sleep(2)

        # Fill email (React-compatible)
        _js_set_input(driver, 'input[type="email"]', data["email"])
        driver.sleep(1)

        # Click "Continue with email"
        driver.run_js("""
            const btns = document.querySelectorAll('button');
            for (const b of btns) {
                const text = b.textContent.trim().toLowerCase();
                if (text.includes('continue') && text.includes('email')) { b.click(); return true; }
            }
            return false;
        """)
        driver.sleep(3)

        # Fill password (React-compatible)
        _js_set_input(driver, 'input[type="password"]', data["password"])
        driver.sleep(0.5)

        # Click Sign In / Log In button
        driver.run_js("""
            const btns = document.querySelectorAll('button[type="submit"], button');
            for (const b of btns) {
                const text = b.textContent.trim().toLowerCase();
                if (text === 'sign in' || text === 'log in' || text === 'login' || text === 'continue') {
                    b.click();
                    return true;
                }
            }
            return false;
        """)
        driver.sleep(5)

        # Check if logged in
        url = driver.run_js("return window.location.href;")

        # Get all cookies
        cookies_raw = driver.run_js("return document.cookie;")
        cookies = []
        if cookies_raw:
            for part in cookies_raw.split(";"):
                part = part.strip()
                if "=" in part:
                    name, value = part.split("=", 1)
                    cookies.append({
                        "name": name.strip(),
                        "value": value.strip(),
                        "domain": ".arena.ai",
                        "path": "/",
                    })

        return {"cookies": cookies, "url": url}

    try:
        login_result = _login_task({"email": email, "password": password})
    except Exception as e:
        logger.error("Botasaurus login failed: %s", e)
        return None
    finally:
        try:
            _login_task.close()
        except Exception:
            pass

    if isinstance(login_result, dict) and login_result.get("cookies"):
        logger.info("Botasaurus login success for %s (%d cookies)", email, len(login_result["cookies"]))
        return login_result["cookies"]

    logger.warning("Botasaurus login returned no cookies for %s", email)
    return None


# ---------------------------------------------------------------------------
# 3. reCAPTCHA token generation
# ---------------------------------------------------------------------------

def get_recaptcha_token_botasaurus(
    action: str = "chat_submit",
    timeout: int = 45,
    headless: bool = False,
) -> Optional[str]:
    """Get Arena recaptcha token using Botasaurus browser runtime."""
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.warning("Botasaurus unavailable: %s", e)
        return None

    @browser(
        headless=headless,
        reuse_driver=True,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _token_task(driver: Driver, data):
        del data
        driver.google_get(f"{ARENA_URL}/video", bypass_cloudflare=True)
        _accept_cookies(driver)

        start = time.time()
        while time.time() - start < timeout:
            state = driver.run_js(
                """
                const siteKey = args.siteKey;
                const action = args.action;

                if (!window.__arenaRecaptchaState) {
                    window.__arenaRecaptchaState = {
                        token: null,
                        error: null,
                        started: false,
                    };
                }
                const s = window.__arenaRecaptchaState;

                if (!s.started && window.grecaptcha && grecaptcha.enterprise) {
                    s.started = true;
                    grecaptcha.enterprise.ready(function () {
                        grecaptcha.enterprise
                            .execute(siteKey, { action })
                            .then((t) => { s.token = t; })
                            .catch((e) => { s.error = String(e); });
                    });
                }

                return {
                    hasGrecaptcha: !!window.grecaptcha,
                    hasEnterprise: !!(window.grecaptcha && grecaptcha.enterprise),
                    started: !!s.started,
                    token: s.token,
                    error: s.error,
                };
                """,
                {"siteKey": RECAPTCHA_SITE_KEY, "action": action},
            )

            if isinstance(state, dict):
                if state.get("token"):
                    return state["token"]
                if state.get("error"):
                    return {"error": state["error"]}

            driver.sleep(1)

        return {"error": f"timeout after {timeout}s"}

    try:
        result = _token_task()
    except Exception as e:
        logger.warning("Botasaurus recaptcha task failed: %s", e)
        return None
    finally:
        try:
            _token_task.close()
        except Exception:
            pass

    if isinstance(result, str) and result:
        return result
    if isinstance(result, dict) and result.get("error"):
        logger.warning("Botasaurus recaptcha error: %s", result["error"])

    return None


# ---------------------------------------------------------------------------
# 4. Full browser-based video generation
# ---------------------------------------------------------------------------

MAX_VIDEO_RETRIES = 2
VIDEO_POLL_INTERVAL = 15  # seconds between UI polls
VIDEO_TIMEOUT = 300  # max seconds to wait for generation


def botasaurus_generate_video(
    email: str,
    password: str,
    prompt: str,
    output_dir: str = "",
) -> dict:
    """Login to Arena and generate a video using botasaurus browser.

    Flow:
      1. Open Arena → Accept cookies
      2. Login with email/password
      3. Navigate to /video
      4. Type prompt → Submit
      5. Wait for video generation (poll UI)
      6. Extract video URL → Download
      7. Return result JSON

    Returns dict with keys:
      - status: "success" | "failed"
      - video_url: URL of the generated video (if success)
      - video_path: local path of downloaded video (if success)
      - prompt: the prompt used
      - reason: error reason (if failed)
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return {"status": "failed", "prompt": prompt, "reason": f"Botasaurus unavailable: {e}"}

    from pathlib import Path
    if output_dir:
        dl_dir = Path(output_dir)
    else:
        dl_dir = Path(__file__).resolve().parent.parent / "data" / "temp_clips"
    dl_dir.mkdir(parents=True, exist_ok=True)

    @browser(
        headless=False,
        reuse_driver=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _video_task(driver: Driver, data):
        _email = data["email"]
        _password = data["password"]
        _prompt = data["prompt"]

        # ── Step 1: Open Arena ──
        logger.info("Step 1: Opening Arena...")
        driver.google_get(f"{ARENA_URL}/video", bypass_cloudflare=True)
        driver.sleep(3)

        # ── Step 2: Accept cookies ──
        logger.info("Step 2: Accepting cookies...")
        _accept_cookies(driver)
        driver.sleep(1)

        # ── Step 3: Login ──
        logger.info("Step 3: Logging in as %s ...", _email)

        # Check if already logged in (e.g. session persisted)
        is_logged = driver.run_js("""
            const btns = document.querySelectorAll('button, a');
            for (const b of btns) {
                const t = b.textContent.trim();
                if (t === 'Login' || t === 'Sign in' || t === 'Log in') return false;
            }
            return true;
        """)

        if not is_logged:
            # Click Login button
            driver.run_js("""
                const btns = document.querySelectorAll('button, a');
                for (const b of btns) {
                    const t = b.textContent.trim();
                    if (t === 'Login' || t === 'Sign in' || t === 'Log in') {
                        b.click();
                        return true;
                    }
                }
                return false;
            """)
            driver.sleep(3)
            _accept_cookies(driver)

            # Wait for email input to appear and detect its actual selector
            email_sel = None
            for _ in range(10):
                email_sel = driver.run_js("""
                    const sels = [
                        'input[type="email"]',
                        'input[name="email"]',
                        'input[autocomplete="email"]',
                        'input[placeholder*="mail"]',
                        'input[placeholder*="Mail"]',
                    ];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el && el.offsetParent !== null) return s;
                    }
                    return '';
                """)
                if email_sel:
                    break
                driver.sleep(1)

            if not email_sel:
                driver.save_screenshot("debug_no_email_field.png")
                return {"error": "Email input field not found in login dialog"}

            logger.info("Email field found: %s", email_sel)
            _js_set_input(driver, email_sel, _email)
            driver.sleep(1)

            # Click "Continue with email"
            driver.run_js("""
                const btns = document.querySelectorAll('button');
                for (const b of btns) {
                    const text = b.textContent.trim().toLowerCase();
                    if (text.includes('continue') && text.includes('email')) {
                        b.click();
                        return true;
                    }
                }
                return false;
            """)
            driver.sleep(3)

            # Poll for EITHER the Agree button OR the password field
            # The Agree dialog blocks the password field from appearing
            pw_sel = None
            for poll_i in range(20):
                # First check if Arena is showing a SIGNUP form instead of login
                # (meaning the email isn't recognized as an existing account)
                is_signup = driver.run_js("""
                    // Check for Create Account button or fullName field = signup form
                    const nameField = document.querySelector('input[name="fullName"]');
                    if (nameField && nameField.offsetParent !== null) return 'signup:fullName';
                    for (const b of document.querySelectorAll('button')) {
                        const t = b.textContent.trim().toLowerCase();
                        if (t.includes('create account') && b.offsetParent !== null) return 'signup:create_account';
                    }
                    return '';
                """)
                if is_signup:
                    logger.warning("Arena shows signup form (%s) — account not recognized", is_signup)
                    return {"error": "account_not_recognized"}

                # Check for Agree button and click it
                agree_result = driver.run_js("""
                    for (const b of document.querySelectorAll('button')) {
                        const t = b.textContent.trim();
                        if ((t === 'Agree' || t === 'I Agree' || t === 'AGREE')
                            && b.offsetParent !== null && !b.disabled) {
                            b.click();
                            return 'clicked:' + t;
                        }
                    }
                    for (const b of document.querySelectorAll('a, label, span, div[role="button"]')) {
                        const t = b.textContent.trim();
                        if ((t === 'Agree' || t === 'I Agree')
                            && b.offsetParent !== null) {
                            b.click();
                            return 'clicked:' + t;
                        }
                    }
                    return 'none';
                """)
                if agree_result and agree_result != 'none':
                    logger.info("Agree button clicked: %s", agree_result)
                    driver.sleep(3)
                    continue

                # Then check for password field
                pw_sel = driver.run_js("""
                    const sels = [
                        'input[type="password"]',
                        'input[name="password"]',
                        'input[autocomplete="current-password"]',
                    ];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el && el.offsetParent !== null) return s;
                    }
                    return '';
                """)
                if pw_sel:
                    break
                driver.sleep(1)

            if not pw_sel:
                # Last resort: try pressing Enter to agree (as the dialog says)
                logger.info("No password field yet — trying Enter key to agree...")
                driver.run_js("""
                    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                    document.dispatchEvent(new KeyboardEvent('keypress', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                    document.dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                """)
                driver.sleep(3)

                # Check for password field one more time
                pw_sel = driver.run_js("""
                    const sels = ['input[type="password"]', 'input[name="password"]'];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el && el.offsetParent !== null) return s;
                    }
                    return '';
                """)

            if not pw_sel:
                driver.save_screenshot("debug_no_password.png")
                return {"error": "Password field not found after email entry / agree"}

            logger.info("Password field found: %s", pw_sel)
            _js_set_input(driver, pw_sel, _password)
            driver.sleep(0.5)

            # Verify the password field has the right value (not the email)
            pw_check = driver.run_js("""
                const el = document.querySelector(args.sel);
                return el ? el.value.length : -1;
            """, {"sel": pw_sel})
            logger.info("Password field value length: %s (expected %d)", pw_check, len(_password))

            # Click Login button — must match the FORM login button, not sidebar submit buttons
            sign_in_clicked = driver.run_js("""
                // Strategy 1: Find submit button with text "Login" (the actual form login button)
                const allBtns = document.querySelectorAll('button[type="submit"]');
                for (const b of allBtns) {
                    const text = b.textContent.trim();
                    if ((text === 'Login' || text === 'Sign in' || text === 'Log in')
                        && b.offsetParent !== null) {
                        b.disabled = false;
                        b.click();
                        return 'submit-text:' + text;
                    }
                }
                // Strategy 2: Find button with login text (any type)
                const btns = document.querySelectorAll('button');
                for (const b of btns) {
                    const text = b.textContent.trim();
                    if ((text === 'Login' || text === 'Sign in' || text === 'Log in')
                        && b.offsetParent !== null) {
                        b.disabled = false;
                        b.click();
                        return 'text:' + text;
                    }
                }
                // Strategy 3: Find submit button inside a form (skip non-form submit buttons)
                const formBtns = document.querySelectorAll('form button[type="submit"]');
                for (const b of formBtns) {
                    if (b.offsetParent !== null) {
                        b.disabled = false;
                        b.click();
                        return 'form-submit';
                    }
                }
                return 'none';
            """)
            logger.info("Sign-in button click result: %s", sign_in_clicked)

            if sign_in_clicked == 'none':
                # Fallback: press Enter in the password field to submit
                logger.info("No sign-in button found, pressing Enter in password field...")
                driver.run_js("""
                    const el = document.querySelector(args.sel);
                    if (el) {
                        el.focus();
                        el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                        el.dispatchEvent(new KeyboardEvent('keypress', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                        el.dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                        // Also try submitting the parent form directly
                        const form = el.closest('form');
                        if (form) form.dispatchEvent(new Event('submit', {bubbles: true}));
                    }
                """, {"sel": pw_sel})

            driver.sleep(5)
            _accept_cookies(driver)

            # Wait for login dialog to close — poll for it
            for wait_i in range(10):
                # Check if Agree dialog appeared after login
                agree_post = driver.run_js("""
                    for (const b of document.querySelectorAll('button')) {
                        const t = b.textContent.trim();
                        if ((t === 'Agree' || t === 'I Agree')
                            && b.offsetParent !== null && !b.disabled) {
                            b.click();
                            return 'clicked:' + t;
                        }
                    }
                    return 'none';
                """)
                if agree_post and agree_post != 'none':
                    logger.info("Agree button clicked after login: %s", agree_post)
                    driver.sleep(3)
                    continue

                # Check if login dialog is still showing
                still_login = driver.run_js("""
                    const pw = document.querySelector('input[type="password"]');
                    if (pw && pw.offsetParent !== null) return true;
                    // Check for "Login to your account" text in a visible dialog
                    const body = document.body.innerText;
                    if (body.includes('Login to your account') && body.includes('Forgot your password')) return true;
                    return false;
                """)
                if not still_login:
                    break
                logger.info("Login dialog still visible (wait %d)...", wait_i)
                driver.sleep(2)

            # Blur focus from password field so it doesn't capture future typing
            driver.run_js("if (document.activeElement) document.activeElement.blur();")

        # Verify login by checking URL or page content
        current_url = driver.run_js("return window.location.href;")
        logger.info("After login, URL: %s", current_url)

        # ── Step 4: Navigate to /video (if not already there) ──
        if "/video" not in current_url:
            logger.info("Step 4: Navigating to /video...")
            driver.get(f"{ARENA_URL}/video")
            driver.sleep(3)
            _accept_cookies(driver)

        # ── Step 5: Enter prompt and submit ──
        logger.info("Step 5: Entering prompt...")

        # Find the textarea / input for the prompt
        prompt_sel = driver.run_js("""
            const sels = [
                'textarea[name="message"]',
                'textarea[placeholder*="escri"]',
                'textarea[placeholder*="prompt"]',
                'textarea[placeholder*="Prompt"]',
                'textarea[placeholder*="video"]',
                'textarea[name="prompt"]',
            ];
            for (const s of sels) {
                const el = document.querySelector(s);
                if (el && el.offsetParent !== null) return s;
            }
            // Fallback: first visible textarea that's not recaptcha
            const allTas = document.querySelectorAll('textarea');
            for (const ta of allTas) {
                if (ta.offsetParent !== null && ta.name !== 'g-recaptcha-response') return 'textarea[name=\"' + ta.name + '\"]';
            }
            return '';
        """)

        if not prompt_sel:
            # Try waiting a bit more
            driver.sleep(3)
            prompt_sel = driver.run_js("""
                const ta = document.querySelector('textarea');
                if (ta && ta.offsetParent !== null) return 'textarea';
                return '';
            """)

        if not prompt_sel:
            driver.save_screenshot("debug_no_prompt_field.png")
            return {"error": "Could not find prompt input field"}

        logger.info("Found prompt field: %s", prompt_sel)
        _js_set_input(driver, prompt_sel, _prompt)
        driver.sleep(1)

        # ── Step 6: Click Submit/Generate ──
        logger.info("Step 6: Submitting prompt...")

        # Capture video URLs before submission to detect new ones
        before_videos = driver.run_js("""
            const urls = new Set();
            document.querySelectorAll('video').forEach(v => {
                if (v.src && v.src.startsWith('http')) urls.add(v.src);
                v.querySelectorAll('source').forEach(s => {
                    if (s.src && s.src.startsWith('http')) urls.add(s.src);
                });
            });
            document.querySelectorAll('a[href*=".mp4"], a[download]').forEach(a => {
                if (a.href && a.href.startsWith('http')) urls.add(a.href);
            });
            return Array.from(urls);
        """) or []
        logger.info("Pre-submission video URLs on page: %d", len(before_videos))

        # Click the submit button (the send/arrow button near the textarea)
        submitted = driver.run_js("""
            // Strategy 1: Find the submit button closest to the textarea (in same form/container)
            const ta = document.querySelector('textarea[name="message"], textarea[placeholder*="escri"]');
            if (ta) {
                // Look for submit button in the same parent container
                let parent = ta.parentElement;
                for (let i = 0; i < 5 && parent; i++) {
                    const btn = parent.querySelector('button[type="submit"]');
                    if (btn && btn.offsetParent !== null && !btn.disabled) {
                        btn.click();
                        return 'container-submit';
                    }
                    parent = parent.parentElement;
                }
            }
            // Strategy 2: Find submit button with send/arrow icon (no text, near bottom)
            const allSubmit = document.querySelectorAll('button[type="submit"]');
            // Get the last visible submit button (likely the prompt one at bottom of page)
            let lastSubmit = null;
            for (const b of allSubmit) {
                if (b.offsetParent !== null && !b.disabled) {
                    const rect = b.getBoundingClientRect();
                    if (rect.bottom > 200) lastSubmit = b;  // skip top-of-page buttons
                }
            }
            if (lastSubmit) {
                lastSubmit.click();
                return 'last-submit';
            }
            // Strategy 3: buttons with generation-related text
            const btns = document.querySelectorAll('button');
            for (const b of btns) {
                const text = b.textContent.trim().toLowerCase();
                if ((text.includes('generate') || text.includes('submit') || text.includes('send')
                     || text.includes('create') || text === 'go')
                    && b.offsetParent !== null && !b.disabled) {
                    b.click();
                    return 'text:' + text;
                }
            }
            // Strategy 4: Press Enter on the textarea
            if (ta) {
                ta.focus();
                ta.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', bubbles: true}));
                return 'enter-key';
            }
            return 'none';
        """)
        logger.info("Submit result: %s", submitted)

        if submitted == "none":
            driver.save_screenshot("debug_no_submit.png")
            return {"error": "Could not find submit button"}

        # ── Step 6b: Click Agree if terms dialog appears after prompt submission ──
        driver.sleep(3)
        for agree_i in range(10):
            agree_post = driver.run_js("""
                for (const b of document.querySelectorAll('button')) {
                    const t = b.textContent.trim();
                    if ((t === 'Agree' || t === 'I Agree')
                        && b.offsetParent !== null && !b.disabled) {
                        b.click();
                        return 'clicked:' + t;
                    }
                }
                return 'none';
            """)
            if agree_post and agree_post != 'none':
                logger.info("Agree button clicked after prompt submit: %s", agree_post)
                driver.sleep(2)
                break
            driver.sleep(1)

        # ── Step 7: Wait for video generation ──
        logger.info("Step 7: Waiting for video generation (timeout=%ds)...", VIDEO_TIMEOUT)

        video_url = None
        start_time = time.time()
        poll_count = 0

        while time.time() - start_time < VIDEO_TIMEOUT:
            driver.sleep(VIDEO_POLL_INTERVAL)
            poll_count += 1
            elapsed = int(time.time() - start_time)

            # Check for Agree button appearing during generation
            driver.run_js("""
                for (const b of document.querySelectorAll('button')) {
                    const t = b.textContent.trim();
                    if ((t === 'Agree' || t === 'I Agree')
                        && b.offsetParent !== null && !b.disabled) {
                        b.click();
                        return 'clicked';
                    }
                }
                return 'none';
            """)

            # Check for rate limiting or error messages
            page_state = driver.run_js("""
                const body = document.body.innerText.toLowerCase();
                const result = {
                    hasError: false,
                    errorText: '',
                    rateLimited: false,
                };

                if (body.includes('rate limit') || body.includes('rate-limit')
                    || body.includes('too many requests') || body.includes('try again later')) {
                    result.rateLimited = true;
                    result.errorText = 'Rate limited';
                }

                // Check for explicit error messages
                const errorEls = document.querySelectorAll('[class*="error"], [role="alert"], .toast-error');
                for (const el of errorEls) {
                    if (el.offsetParent !== null && el.textContent.trim()) {
                        result.hasError = true;
                        result.errorText = el.textContent.trim().substring(0, 200);
                        break;
                    }
                }

                return result;
            """)

            if isinstance(page_state, dict):
                if page_state.get("rateLimited"):
                    return {"error": "Rate limited", "rate_limited": True}
                if page_state.get("hasError"):
                    return {"error": f"Generation error: {page_state['errorText']}"}

            # Check for new video URLs
            current_videos = driver.run_js("""
                const urls = new Set();

                // Check <video> elements
                document.querySelectorAll('video').forEach(v => {
                    if (v.src && v.src.startsWith('http')) urls.add(v.src);
                    v.querySelectorAll('source').forEach(s => {
                        if (s.src && s.src.startsWith('http')) urls.add(s.src);
                    });
                });

                // Check for download links
                document.querySelectorAll('a[href*=".mp4"], a[download]').forEach(a => {
                    if (a.href && a.href.startsWith('http')) urls.add(a.href);
                });

                return Array.from(urls);
            """) or []

            # Filter: only truly new URLs, exclude known ad/static videos
            AD_PATTERNS = ['youtube-channel-ad', 'promo', 'demo-video', 'placeholder', 'sample-video']
            new_videos = []
            for u in current_videos:
                if u in before_videos:
                    continue
                url_lower = u.lower()
                if any(pat in url_lower for pat in AD_PATTERNS):
                    logger.info("Skipping ad/static video URL: %s", u[:80])
                    continue
                new_videos.append(u)

            if new_videos:
                video_url = new_videos[0]
                logger.info("Video URL found after %ds (poll #%d): %s", elapsed, poll_count, video_url[:100])
                break

            # Also check for video blob URLs or data that might contain a URL
            blob_or_pending = driver.run_js("""
                // Check if any video element has a blob: source (means it's playing)
                const videos = document.querySelectorAll('video');
                for (const v of videos) {
                    if (v.src && v.src.startsWith('blob:') && v.readyState >= 2) {
                        return {hasBlobVideo: true, readyState: v.readyState};
                    }
                }
                // Check for loading/generating indicators
                const body = document.body.innerText.toLowerCase();
                const isGenerating = body.includes('generating') || body.includes('processing')
                    || body.includes('loading') || body.includes('creating');
                return {hasBlobVideo: false, isGenerating: isGenerating};
            """)

            if isinstance(blob_or_pending, dict) and blob_or_pending.get("hasBlobVideo"):
                logger.info("Video playing as blob (poll #%d, %ds). Checking for final URL...", poll_count, elapsed)
                # Wait a bit more — Arena often switches from blob to final URL
                driver.sleep(5)
                final_check = driver.run_js("""
                    const urls = new Set();
                    document.querySelectorAll('video').forEach(v => {
                        if (v.src && v.src.startsWith('http')) urls.add(v.src);
                        v.querySelectorAll('source').forEach(s => {
                            if (s.src && s.src.startsWith('http')) urls.add(s.src);
                        });
                    });
                    document.querySelectorAll('a[href*=".mp4"], a[download]').forEach(a => {
                        if (a.href && a.href.startsWith('http')) urls.add(a.href);
                    });
                    return Array.from(urls);
                """) or []
                new_final = [u for u in final_check if u not in before_videos]
                if new_final:
                    video_url = new_final[0]
                    logger.info("Final video URL resolved: %s", video_url[:100])
                    break

            logger.info("Poll #%d (%ds/%ds): no video yet", poll_count, elapsed, VIDEO_TIMEOUT)

        if not video_url:
            # Last resort: try to extract URL from network requests via page content
            video_url = driver.run_js("""
                const html = document.documentElement.innerHTML;
                const matches = html.match(/https?:\\/\\/[^"'\\s]+\\.mp4[^"'\\s]*/g);
                if (matches && matches.length > 0) {
                    // Filter out known ad/static videos
                    const filtered = matches.filter(u =>
                        !u.includes('youtube-channel-ad') && !u.includes('promo')
                        && !u.includes('demo-video') && !u.includes('placeholder')
                    );
                    return filtered.length > 0 ? filtered[filtered.length - 1] : null;
                }
                return null;
            """)

        if not video_url:
            driver.save_screenshot("debug_no_video.png")
            return {"error": f"No video generated within {VIDEO_TIMEOUT}s"}

        return {"video_url": video_url}

    # ── Run with retries ──
    last_error = None
    for attempt in range(1, MAX_VIDEO_RETRIES + 1):
        logger.info("=== Video generation attempt %d/%d ===", attempt, MAX_VIDEO_RETRIES)
        try:
            task_result = _video_task({"email": email, "password": password, "prompt": prompt})
        except Exception as e:
            logger.error("Botasaurus video task crashed (attempt %d): %s", attempt, e)
            last_error = str(e)
            continue
        finally:
            try:
                _video_task.close()
            except Exception:
                pass

        if not isinstance(task_result, dict):
            last_error = "Task returned non-dict result"
            continue

        if task_result.get("error"):
            last_error = task_result["error"]
            logger.warning("Attempt %d failed: %s", attempt, last_error)
            if task_result.get("rate_limited"):
                return {"status": "failed", "prompt": prompt, "reason": "Rate limited", "rate_limited": True}
            continue

        video_url = task_result.get("video_url")
        if not video_url:
            last_error = "No video URL in result"
            continue

        # ── Download the video ──
        logger.info("Downloading video: %s", video_url[:100])
        try:
            import requests as std_requests
            r = std_requests.get(video_url, timeout=120, headers={"Referer": ARENA_URL})
            if r.status_code == 200 and len(r.content) > 500_000:
                ts = int(time.time())
                filename = f"arena_video_{ts}.mp4"
                video_path = dl_dir / filename
                video_path.write_bytes(r.content)
                logger.info("Video saved: %s (%.1f KB)", video_path, len(r.content) / 1024)
                return {
                    "status": "success",
                    "video_url": video_url,
                    "video_path": str(video_path),
                    "prompt": prompt,
                }
            elif r.status_code == 200 and len(r.content) <= 500_000:
                last_error = f"Downloaded video too small ({len(r.content)} bytes) — likely an ad/placeholder"
                logger.warning(last_error)
            else:
                last_error = f"Download failed: HTTP {r.status_code}, size {len(r.content)}"
                logger.warning(last_error)
        except Exception as e:
            last_error = f"Download error: {e}"
            logger.error(last_error)

    return {"status": "failed", "prompt": prompt, "reason": last_error or "Unknown error"}
