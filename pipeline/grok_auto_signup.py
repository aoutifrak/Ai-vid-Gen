"""
grok_auto_signup.py — Automated Grok account creation using temp mail.

Uses Guerrilla Mail (free, no API key required) for temporary email
addresses and CamoufFox for browser automation to create X.com accounts
that can be used with Grok.

Usage:
    python main.py --create-account              # Create one account
    python main.py --create-account --headless   # Headless mode
"""

import os
import re
import time
import random
import string
import logging
import tempfile
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# Guerrilla Mail free REST API (no signup/API key needed)
GUERRILLA_MAIL_API = "https://api.guerrillamail.com/ajax.php"

# X.com signup URL (Grok requires an X / Twitter account)
SIGNUP_URL = "https://x.com/i/flow/signup"

# Timeout waiting for verification email (seconds)
EMAIL_WAIT_TIMEOUT = 120
EMAIL_POLL_INTERVAL = 5

# Auth cookies we care about on grok.com / x.com
_AUTH_COOKIE_NAMES = {
    "auth_token", "ct0", "twid", "kdt",
    "sso", "sso-rw", "x-userid",
    "x-anonuserid", "x-challenge", "x-signature", "cf_clearance",
}

# Indicators that a captcha is present on the page
_CAPTCHA_INDICATORS = [
    "captcha", "verify you're human", "i'm not a robot",
    "arkose", "funcaptcha", "challenge", "robot",
]


# ---------------------------------------------------------------------------
# Temp-mail helpers
# ---------------------------------------------------------------------------

class TempMailClient:
    """Guerrilla Mail temporary-email client (free, no account needed)."""

    def __init__(self):
        self.sid_token: Optional[str] = None
        self.email_address: Optional[str] = None
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            )
        })

    def get_email(self) -> Optional[str]:
        """Request a new temporary email address from Guerrilla Mail."""
        try:
            resp = self._session.get(
                GUERRILLA_MAIL_API,
                params={"f": "get_email_address"},
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            self.sid_token = data.get("sid_token")
            self.email_address = data.get("email_addr")
            logger.info("Temp email obtained: %s", self.email_address)
            return self.email_address
        except Exception as exc:
            logger.error("Failed to get temp email: %s", exc)
            return None

    def wait_for_email(self, timeout: int = EMAIL_WAIT_TIMEOUT) -> Optional[str]:
        """Poll Guerrilla Mail until an email arrives; return its body text."""
        if not self.sid_token:
            logger.error("No session token — call get_email() first")
            return None

        logger.info("Polling for incoming email (timeout %ds)...", timeout)
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                resp = self._session.get(
                    GUERRILLA_MAIL_API,
                    params={
                        "f": "get_email_list",
                        "offset": 0,
                        "sid_token": self.sid_token,
                    },
                    timeout=15,
                )
                resp.raise_for_status()
                mail_list = resp.json().get("list", [])
                if mail_list:
                    mail_id = mail_list[0].get("mail_id")
                    if mail_id:
                        body = self._fetch_body(mail_id)
                        if body:
                            return body
            except Exception as exc:
                logger.debug("Email poll error: %s", exc)

            remaining = int(deadline - time.time())
            logger.debug("No email yet — %ds remaining", remaining)
            time.sleep(EMAIL_POLL_INTERVAL)

        logger.error("Timed out waiting for verification email")
        return None

    def _fetch_body(self, mail_id: str) -> Optional[str]:
        """Fetch the plain-text / HTML body of a single email."""
        try:
            resp = self._session.get(
                GUERRILLA_MAIL_API,
                params={
                    "f": "fetch_email",
                    "email_id": mail_id,
                    "sid_token": self.sid_token,
                },
                timeout=15,
            )
            resp.raise_for_status()
            data = resp.json()
            return data.get("mail_body") or data.get("mail_body_html") or ""
        except Exception as exc:
            logger.error("Failed to fetch email body: %s", exc)
            return None


def _extract_verification_code(email_body: str) -> Optional[str]:
    """Extract a numeric verification code from an email body."""
    if not email_body:
        return None
    # Strip HTML tags for easier matching
    plain = re.sub(r"<[^>]+>", " ", email_body)
    # 6-digit codes (X.com standard)
    for pattern in (r"\b(\d{6})\b", r"\b(\d{8})\b"):
        m = re.search(pattern, plain)
        if m:
            return m.group(1)
    return None


def _random_display_name() -> str:
    """Generate a random display name."""
    first = random.choice([
        "Alex", "Jordan", "Taylor", "Morgan", "Casey",
        "Riley", "Avery", "Quinn", "Drew", "Blake",
    ])
    last = random.choice([
        "Smith", "Johnson", "Williams", "Brown", "Jones",
        "Garcia", "Miller", "Davis", "Wilson", "Moore",
    ])
    return f"{first} {last}"


def _random_password(length: int = 16) -> str:
    """Generate a strong random password meeting common site requirements."""
    # Extended special-character set for higher entropy
    specials = "!@#$%^&*()_+-=[]{}|;:,.<>?"
    pool = string.ascii_letters + string.digits + specials
    # Guarantee at least one of each required character class
    core = (
        random.choice(string.ascii_uppercase)
        + random.choice(string.ascii_lowercase)
        + random.choice(string.digits)
        + random.choice(specials)
    )
    rest = "".join(random.choices(pool, k=length - len(core)))
    pwd = list(core + rest)
    random.shuffle(pwd)
    return "".join(pwd)


# ---------------------------------------------------------------------------
# Main signup class
# ---------------------------------------------------------------------------

class GrokAutoSignup:
    """
    Automate creation of an X.com / Grok account using a temp email.

    Flow:
        1. Get a temp email from Guerrilla Mail.
        2. Open CamoufFox and navigate to x.com/i/flow/signup.
        3. Fill name, email, date-of-birth; advance through the form.
        4. Handle captcha if detected (pauses for manual solve).
        5. Retrieve the verification code from Guerrilla Mail.
        6. Enter the code, set a password, skip optional steps.
        7. Return account info dict with cookies for AccountManager.
    """

    def __init__(self, headless: bool = False):
        self.headless = headless
        self._mail = TempMailClient()

        self._Camoufox = None
        self.HAS_CAMOUFOX = False
        try:
            from camoufox.sync_api import Camoufox
            self._Camoufox = Camoufox
            self.HAS_CAMOUFOX = True
        except ImportError:
            pass

        self._camoufox_mgr = None
        self._ctx = None
        self._page = None

    # ── Browser lifecycle ────────────────────────────────────────────

    def _start_browser(self):
        """Launch a fresh CamoufFox session (no persistent profile)."""
        tmp_dir = Path(tempfile.mkdtemp(prefix="grok_signup_"))
        logger.info("Using temp profile dir: %s", tmp_dir)
        if not os.environ.get("DISPLAY") and not self.headless:
            # DISPLAY must be set before launching any GUI (including headful CamoufFox)
            os.environ["DISPLAY"] = ":0.0"
        self._camoufox_mgr = self._Camoufox(
            headless=self.headless,
            humanize=True,
            disable_coop=True,
            locale="en-US",
            # i_know_what_im_doing bypasses CamoufFox's internal consistency
            # warnings that fire when automation touches real sign-up flows.
            i_know_what_im_doing=True,
            window=(1280, 800),
        )
        self._ctx = self._camoufox_mgr.__enter__()
        self._page = self._ctx.new_page()

    def _stop_browser(self):
        if self._camoufox_mgr:
            try:
                self._camoufox_mgr.__exit__(None, None, None)
            except Exception:
                pass
            self._camoufox_mgr = None
            self._ctx = None
            self._page = None

    # ── Captcha handling ─────────────────────────────────────────────

    def _handle_captcha(self, page, timeout: int = 120):
        """
        Detect a captcha and wait for the user to solve it manually.

        CamoufFox already bypasses Cloudflare; this handles any
        additional challenge (e.g. FunCaptcha / Arkose on x.com).
        """
        try:
            body = (page.inner_text("body") or "")[:1500].lower()
        except Exception:
            return

        if not any(ind in body for ind in _CAPTCHA_INDICATORS):
            return

        logger.info("Captcha detected — waiting up to %ds for manual solve", timeout)
        print(
            f"\n   🤖  Captcha detected in the browser.\n"
            f"   Please solve it manually within {timeout}s.\n"
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            time.sleep(3)
            try:
                new_body = (page.inner_text("body") or "")[:1500].lower()
                if not any(ind in new_body for ind in _CAPTCHA_INDICATORS):
                    logger.info("Captcha resolved — continuing")
                    return
            except Exception:
                continue
        logger.warning("Captcha timeout — proceeding anyway")

    # ── Form helpers ─────────────────────────────────────────────────

    def _click_next(self, page) -> bool:
        """Click a visible Next / Sign up button."""
        for sel in [
            'div[role="button"]:has-text("Next")',
            'button:has-text("Next")',
            'div[role="button"]:has-text("Sign up")',
            'button:has-text("Sign up")',
        ]:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.click()
                    return True
            except Exception:
                continue
        return False

    def _skip_optional(self, page, attempts: int = 6):
        """Click Skip on optional profile steps (avatar, topics, etc.)."""
        for _ in range(attempts):
            found = False
            for sel in [
                'div[role="button"]:has-text("Skip")',
                'button:has-text("Skip")',
                'a:has-text("Skip")',
                'div[role="button"]:has-text("Not now")',
            ]:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.click()
                        time.sleep(1.5)
                        found = True
                        break
                except Exception:
                    continue
            if not found:
                break

    # ── Main entry point ─────────────────────────────────────────────

    def create_account(self) -> Optional[dict]:
        """
        Create a new Grok/X.com account using a temporary email.

        Returns:
            dict with keys: name, email, password, cookies
            or None on failure.
        """
        if not self.HAS_CAMOUFOX:
            logger.error(
                "CamoufFox is not installed. "
                "Run: pip install camoufox[geoip] && camoufox fetch"
            )
            return None

        # Step 1 — get temp email
        email = self._mail.get_email()
        if not email:
            logger.error("Could not obtain a temporary email address")
            return None

        display_name = _random_display_name()
        password = _random_password()
        logger.info("Attempting signup: %s <%s>", display_name, email)

        try:
            self._start_browser()
            page = self._page

            # Step 2 — navigate to signup
            logger.info("Navigating to %s", SIGNUP_URL)
            page.goto(SIGNUP_URL, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)

            # Step 3 — fill name
            try:
                name_input = page.wait_for_selector('input[name="name"]', timeout=15_000)
                name_input.fill(display_name)
                time.sleep(0.5)
            except Exception as exc:
                logger.error("Name input not found: %s", exc)
                return None

            # Step 4 — fill email (might show phone first)
            email_input = page.query_selector('input[name="email"]')
            if not email_input:
                # Try "Use email" link
                for sel in [
                    'a[href*="email"]',
                    'button:has-text("Use email")',
                    'span:has-text("Use email")',
                ]:
                    try:
                        el = page.query_selector(sel)
                        if el and el.is_visible():
                            el.click()
                            time.sleep(1)
                            break
                    except Exception:
                        continue
                email_input = page.query_selector('input[name="email"]')

            if email_input:
                email_input.fill(email)
                time.sleep(0.5)
            else:
                logger.warning("Email input not found — form layout may have changed")

            # Step 5 — fill date of birth (randomised to avoid fingerprinting)
            try:
                month_sel = page.query_selector('select[name="month"]')
                day_sel = page.query_selector('select[name="day"]')
                year_sel = page.query_selector('select[name="year"]')
                if month_sel:
                    month_sel.select_option(str(random.randint(1, 12)))
                if day_sel:
                    day_sel.select_option(str(random.randint(1, 28)))
                if year_sel:
                    year_sel.select_option(str(random.randint(1980, 1999)))
                time.sleep(0.5)
            except Exception as exc:
                logger.debug("DOB fill error (non-fatal): %s", exc)

            # Step 6 — advance past step 1
            self._click_next(page)
            time.sleep(2)

            # Step 7 — handle captcha if present
            self._handle_captcha(page)

            # Step 8 — confirm / "Sign up" button
            self._click_next(page)
            time.sleep(2)

            # Step 9 — wait for verification email
            logger.info("Waiting for verification email at %s ...", email)
            email_body = self._mail.wait_for_email(timeout=EMAIL_WAIT_TIMEOUT)
            if not email_body:
                logger.error("No verification email received within timeout")
                return None

            # Step 10 — extract and enter verification code
            code = _extract_verification_code(email_body)
            if not code:
                logger.error("Could not extract verification code from email body")
                return None
            logger.info("Verification code: %s", code)

            try:
                code_input = page.wait_for_selector(
                    'input[name="verfication_code"], '
                    'input[name="verification_code"], '
                    'input[data-testid="ocfEnterTextTextInput"], '
                    'input[autocomplete="one-time-code"]',
                    timeout=15_000,
                )
                code_input.fill(code)
                time.sleep(0.5)
                self._click_next(page)
                time.sleep(2)
            except Exception as exc:
                logger.error("Could not enter verification code: %s", exc)
                return None

            # Step 11 — set password
            try:
                pwd_input = page.wait_for_selector(
                    'input[name="password"]', timeout=15_000
                )
                pwd_input.fill(password)
                time.sleep(0.5)
                self._click_next(page)
                time.sleep(2)
            except Exception as exc:
                logger.error("Password step failed: %s", exc)
                return None

            # Step 12 — skip optional steps (avatar, topics, notifications…)
            self._skip_optional(page)

            # Step 13 — extract auth cookies
            time.sleep(3)
            all_cookies = page.context.cookies()
            auth_cookies = [c for c in all_cookies if c.get("name") in _AUTH_COOKIE_NAMES]

            if not auth_cookies:
                # Navigate to grok.com to pick up SSO cookies
                logger.info("No auth cookies yet — navigating to grok.com...")
                page.goto("https://grok.com", wait_until="domcontentloaded", timeout=30_000)
                time.sleep(3)
                all_cookies = page.context.cookies()
                auth_cookies = [
                    c for c in all_cookies if c.get("name") in _AUTH_COOKIE_NAMES
                ]

            logger.info(
                "Account created: %s <%s> — %d auth cookies",
                display_name, email, len(auth_cookies),
            )
            return {
                "name": display_name,
                "email": email,
                "password": password,
                "cookies": auth_cookies,
            }

        except Exception as exc:
            logger.exception("Account creation failed: %s", exc)
            return None
        finally:
            self._stop_browser()
