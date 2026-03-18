"""
grok_account_creator.py — Automatically create Grok accounts via temp mail.

Uses the free mail.tm REST API (https://api.mail.tm) for disposable email
addresses — no registration or API key required.

The automation flow:
  1. Create a temporary email address via mail.tm.
  2. Open grok.com in CamoufFox and click "Sign up".
  3. Complete the X/Twitter account registration form.
  4. Solve captchas via FreeCaptchaSolver (audio challenge / capsolver).
  5. Retrieve the confirmation email and click the verification link.
  6. Save the resulting cookies to AccountManager.

Usage (standalone):
    python -m pipeline.grok_account_creator --count 2

Usage (from code):
    from pipeline.grok_account_creator import GrokAccountCreator
    from pipeline.account_manager import AccountManager
    from pipeline.config import PROJECT_ROOT

    mgr = AccountManager(PROJECT_ROOT / "credentials")
    creator = GrokAccountCreator(account_manager=mgr)
    ok = creator.create_account(name="auto_01")
"""

import os
import re
import time
import json
import uuid
import random
import secrets
import string
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# ── mail.tm API wrapper ───────────────────────────────────────────────────────

class TempMailClient:
    """
    Thin wrapper around the mail.tm REST API.

    Creates a disposable mailbox and polls for incoming messages.
    All operations use the ``requests`` library which is already in requirements.
    """

    BASE_URL = "https://api.mail.tm"

    def __init__(self):
        try:
            import requests
            self._session = requests.Session()
            self._session.headers["Accept"] = "application/json"
        except ImportError as exc:
            raise RuntimeError("'requests' package is required") from exc

        self.address: str = ""
        self.password: str = ""
        self._token: str = ""

    # ── Domain / address creation ─────────────────────────────────────────────

    def _get_domain(self) -> str:
        """Return a currently active mail.tm domain."""
        resp = self._session.get(f"{self.BASE_URL}/domains", timeout=15)
        resp.raise_for_status()
        domains = resp.json().get("hydra:member", [])
        if not domains:
            raise RuntimeError("mail.tm returned no active domains")
        return domains[0]["domain"]

    def create_mailbox(self) -> tuple[str, str]:
        """
        Create a new mailbox.

        Returns (email_address, password).
        """
        domain = self._get_domain()
        local = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
        password = "".join(random.choices(string.ascii_letters + string.digits + "!@#$", k=16))
        address = f"{local}@{domain}"

        payload = {"address": address, "password": password}
        resp = self._session.post(f"{self.BASE_URL}/accounts", json=payload, timeout=15)
        resp.raise_for_status()

        self.address = address
        self.password = password
        logger.info("Created temp mailbox: %s", address)
        return address, password

    def authenticate(self) -> str:
        """Authenticate and cache the JWT token.  Returns the token."""
        resp = self._session.post(
            f"{self.BASE_URL}/token",
            json={"address": self.address, "password": self.password},
            timeout=15,
        )
        resp.raise_for_status()
        self._token = resp.json()["token"]
        self._session.headers["Authorization"] = f"Bearer {self._token}"
        return self._token

    # ── Message retrieval ─────────────────────────────────────────────────────

    def wait_for_message(
        self,
        timeout: int = 120,
        subject_contains: str = "",
    ) -> Optional[dict]:
        """
        Poll the inbox until a matching message arrives.

        Args:
            timeout: Maximum seconds to wait.
            subject_contains: Optional case-insensitive substring to match
                              in the message subject.

        Returns:
            The first matching message dict, or None on timeout.
        """
        if not self._token:
            self.authenticate()

        deadline = time.time() + timeout
        logger.info("Waiting for email (up to %ds)...", timeout)

        while time.time() < deadline:
            time.sleep(5)
            try:
                resp = self._session.get(f"{self.BASE_URL}/messages", timeout=15)
                if not resp.ok:
                    continue
                messages = resp.json().get("hydra:member", [])
                for msg in messages:
                    subject = msg.get("subject", "")
                    if not subject_contains or subject_contains.lower() in subject.lower():
                        # Fetch full message body
                        msg_id = msg["id"]
                        full = self._session.get(
                            f"{self.BASE_URL}/messages/{msg_id}", timeout=15
                        ).json()
                        logger.info("Received email: %s", subject)
                        return full
            except Exception as e:
                logger.debug("Inbox poll error: %s", e)

        logger.warning("Timed out waiting for email after %ds", timeout)
        return None

    def extract_links(self, message: dict) -> list[str]:
        """Extract all https:// links from a message body."""
        html = message.get("html", [""])[0] if message.get("html") else ""
        text = message.get("text", "")
        combined = html + " " + text
        return re.findall(r'https?://[^\s"\'<>]+', combined)


# ── Account creator ───────────────────────────────────────────────────────────

class GrokAccountCreator:
    """
    Automates the creation of Grok accounts using a temporary email address.

    Requires CamoufFox (already in requirements) and uses FreeCaptchaSolver
    for any CAPTCHA challenges encountered during sign-up.
    """

    GROK_URL = "https://grok.com"
    X_SIGNUP_URL = "https://x.com/i/flow/signup"

    def __init__(
        self,
        account_manager=None,
        headless: bool = True,
        capsolver_api_key: str = "",
        profile_base: str = "auto_account",
    ):
        """
        Args:
            account_manager: An AccountManager instance. When provided, the
                             new account is saved automatically after creation.
            headless: Run the browser headless (default True).
            capsolver_api_key: Optional capsolver.com API key for fast captcha
                               solving.  Falls back to the free audio-challenge
                               method when omitted.
            profile_base: Prefix for CamoufFox profile directory names.
        """
        self.account_manager = account_manager
        self.headless = headless
        self.profile_base = profile_base

        from pipeline.captcha_solver import FreeCaptchaSolver
        self.captcha_solver = FreeCaptchaSolver(api_key=capsolver_api_key)

        try:
            from pipeline.config import PROJECT_ROOT
            self.project_root = PROJECT_ROOT
        except ImportError:
            self.project_root = Path(".")

    # ── Public API ────────────────────────────────────────────────────────────

    def create_account(self, name: str = "") -> bool:
        """
        Create a new Grok account using a temporary email address.

        The account is registered on X (Twitter) and then the resulting
        cookies are saved to AccountManager under *name*.

        Args:
            name: Account label.  Defaults to a UUID-based name.

        Returns:
            True on success.
        """
        if not name:
            name = f"auto_{uuid.uuid4().hex[:8]}"

        logger.info("Creating new Grok account: %s", name)
        print(f"\n🤖  Auto-creating Grok account '{name}' via temp mail...")

        mail_client = TempMailClient()
        try:
            email, password = mail_client.create_mailbox()
        except Exception as e:
            logger.error("Failed to create temp mailbox: %s", e)
            print(f"   ❌  Temp mail creation failed: {e}")
            return False

        print(f"   📧  Temp email: {email}")

        profile_dir = (
            self.project_root / "credentials" / "camoufox_data" / "grok" /
            f"{self.profile_base}_{name}"
        )
        profile_dir.mkdir(parents=True, exist_ok=True)

        try:
            from camoufox.sync_api import Camoufox
        except ImportError:
            logger.error("CamoufFox not installed. Run: pip install camoufox[geoip] && camoufox fetch")
            print("   ❌  CamoufFox not installed.")
            return False

        cam = Camoufox(
            persistent_context=True,
            user_data_dir=str(profile_dir),
            headless=self.headless,
            humanize=True,
            disable_coop=True,
            locale="en-US",
            i_know_what_im_doing=True,
            window=(1280, 800),
        )

        ctx = cam.__enter__()
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            cookies = self._register_via_x(page, email, password, mail_client)
            if not cookies:
                print("   ❌  Account registration failed.")
                return False

            if self.account_manager:
                ok = self.account_manager.add_account(name, cookies)
                if ok:
                    print(f"   ✅  Account '{name}' saved ({len(cookies)} cookies)")
                return ok
            else:
                logger.info("No AccountManager provided — cookies not saved")
                return True

        except Exception as e:
            logger.exception("Account creation error: %s", e)
            print(f"   ❌  Error: {e}")
            return False
        finally:
            try:
                cam.__exit__(None, None, None)
            except Exception:
                pass

    def create_accounts(self, count: int, name_prefix: str = "auto") -> list[str]:
        """
        Create *count* new Grok accounts in sequence.

        Returns:
            List of successfully created account names.
        """
        created = []
        for i in range(count):
            name = f"{name_prefix}_{i + 1:02d}"
            ok = self.create_account(name=name)
            if ok:
                created.append(name)
            if i < count - 1:
                time.sleep(10)  # brief pause between creations
        return created

    # ── Registration flow ─────────────────────────────────────────────────────

    def _register_via_x(self, page, email: str, password: str,
                         mail_client: TempMailClient) -> list[dict]:
        """
        Complete X/Twitter sign-up and return the resulting Grok cookies.

        Returns an empty list on failure.
        """
        print("   🌐  Navigating to X sign-up...")
        page.goto(self.X_SIGNUP_URL, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(3)

        # Solve any initial captcha
        self.captcha_solver.solve(page)

        # Fill the sign-up form
        if not self._fill_signup_form(page, email):
            logger.error("Could not complete sign-up form")
            return []

        # Handle SMS / email verification steps
        verified = self._handle_verification(page, mail_client)
        if not verified:
            logger.error("Verification step failed")
            return []

        # Set password
        self._set_password(page, password)

        # Navigate to Grok and capture cookies
        print("   🔑  Navigating to grok.com to capture session cookies...")
        page.goto(self.GROK_URL, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(5)
        self.captcha_solver.solve(page)

        cookies = page.context.cookies()
        auth_cookie_names = {
            "sso", "sso-rw", "x-userid",
            "x-anonuserid", "x-challenge",
            "x-signature", "cf_clearance",
            "auth_token", "ct0",
        }
        grok_cookies = [
            c for c in cookies
            if c.get("name") in auth_cookie_names
            or ".grok.com" in c.get("domain", "")
            or ".x.com" in c.get("domain", "")
            or ".twitter.com" in c.get("domain", "")
        ]
        logger.info("Captured %d auth cookies for new account", len(grok_cookies))
        return grok_cookies

    def _fill_signup_form(self, page, email: str) -> bool:
        """Fill in the X sign-up form fields."""
        try:
            # Generate a random display name
            display_name = "".join(random.choices(string.ascii_letters, k=8)).capitalize()
            birth_year = random.randint(1985, 2000)

            # Name field
            for sel in ['input[name="name"]', 'input[autocomplete="name"]',
                        '[data-testid="signupName"]']:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.click()
                    el.fill(display_name)
                    logger.info("Filled name: %s", display_name)
                    break

            time.sleep(0.5)

            # Email / phone field
            for sel in ['input[name="email"]', 'input[type="email"]',
                        '[data-testid="signupEmail"]']:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.click()
                    el.fill(email)
                    logger.info("Filled email: %s", email)
                    break

            time.sleep(0.5)

            # Date of birth — month, day, year selects
            for sel, value in [
                ('select[name="month"]', str(random.randint(1, 12))),
                ('select[name="day"]',   str(random.randint(1, 28))),
                ('select[name="year"]',  str(birth_year)),
            ]:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.select_option(value=value)
                    time.sleep(0.3)

            # Solve any captcha before submitting
            self.captcha_solver.solve(page)

            # Click Next / Sign Up button
            for sel in [
                'div[data-testid="ocfSignupButton"]',
                'button:has-text("Next")',
                'button:has-text("Sign up")',
                '[role="button"]:has-text("Next")',
            ]:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    logger.info("Clicked Next/Sign up button")
                    time.sleep(3)
                    break

            return True
        except Exception as e:
            logger.warning("Sign-up form fill error: %s", e)
            return False

    def _handle_verification(self, page, mail_client: TempMailClient) -> bool:
        """Handle email verification step."""
        try:
            # Wait for verification code input to appear
            time.sleep(5)
            code_input = None
            for sel in [
                'input[data-testid="ocfEnterTextTextInput"]',
                'input[name="verfication_code"]',
                'input[autocomplete="one-time-code"]',
                'input[name="code"]',
            ]:
                code_input = page.query_selector(sel)
                if code_input and code_input.is_visible():
                    break
                code_input = None

            if not code_input:
                logger.info("No verification code input found — skipping")
                return True

            logger.info("Verification code required — checking temp mailbox...")
            print("   📬  Waiting for verification email...")

            mail_client.authenticate()
            msg = mail_client.wait_for_message(timeout=120, subject_contains="verification")
            if not msg:
                msg = mail_client.wait_for_message(timeout=60)  # broader search
            if not msg:
                logger.error("Verification email not received")
                return False

            # Extract 6-digit code from email
            all_text = (msg.get("text", "") or "") + " ".join(
                (msg.get("html", []) or [])
            )
            codes = re.findall(r'\b(\d{6,8})\b', all_text)
            if not codes:
                # Try links
                links = mail_client.extract_links(msg)
                for link in links:
                    if "confirm" in link or "verif" in link:
                        page.goto(link, wait_until="domcontentloaded", timeout=30_000)
                        time.sleep(3)
                        return True
                logger.error("No verification code found in email")
                return False

            code = codes[0]
            logger.info("Found verification code: %s", code)
            code_input.click()
            code_input.fill(code)
            time.sleep(0.5)

            for sel in ['button[data-testid="ocfEnterTextNextButton"]',
                        'button:has-text("Next")',
                        'div[data-testid="ocfEnterTextNextButton"]']:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    time.sleep(3)
                    break

            return True
        except Exception as e:
            logger.warning("Verification handling error: %s", e)
            return False

    def _set_password(self, page, password: str) -> bool:
        """Fill in the password field if present."""
        try:
            time.sleep(2)
            for sel in ['input[name="password"]', 'input[type="password"]',
                        '[data-testid="signupPassword"]']:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.click()
                    el.fill(password)
                    time.sleep(0.5)
                    for btn_sel in ['button:has-text("Next")', 'button:has-text("Sign up")',
                                    'div[data-testid="ocfSignupButton"]']:
                        btn = page.query_selector(btn_sel)
                        if btn and btn.is_visible():
                            btn.click()
                            time.sleep(3)
                            return True
            return True
        except Exception as e:
            logger.warning("Set password error: %s", e)
            return False


# ── CLI entry point ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    from pipeline.account_manager import AccountManager
    from pipeline.config import PROJECT_ROOT
    from pipeline.pipeline_logger import setup_logging

    setup_logging(log_file=PROJECT_ROOT / "pipeline.log", level="INFO")

    parser = argparse.ArgumentParser(description="Auto-create Grok accounts via temp mail")
    parser.add_argument("--count", type=int, default=1, help="Number of accounts to create")
    parser.add_argument("--prefix", default="auto", help="Name prefix for new accounts")
    parser.add_argument("--headless", action="store_true", help="Run browser headless")
    parser.add_argument("--capsolver-key", default="", help="capsolver.com API key (optional)")
    args = parser.parse_args()

    mgr = AccountManager(PROJECT_ROOT / "credentials")
    creator = GrokAccountCreator(
        account_manager=mgr,
        headless=args.headless,
        capsolver_api_key=args.capsolver_key,
    )

    created = creator.create_accounts(count=args.count, name_prefix=args.prefix)
    print(f"\n✅  Created {len(created)}/{args.count} accounts: {', '.join(created)}")
