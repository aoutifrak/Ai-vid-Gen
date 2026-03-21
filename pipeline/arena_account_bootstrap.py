"""
arena_account_bootstrap.py - Automatic arena.ai account provisioning with temp mail.

This module creates temporary email inboxes, signs up on arena.ai, verifies the
email, logs in, navigates to /video, and stores resulting auth cookies via
AccountManager for later reuse/rotation.
"""

import logging
import random
import re
import string
import time
from dataclasses import dataclass
from typing import Optional

import requests

from pipeline.account_manager import AccountManager
from pipeline.chrome_video_generator import ChromeVideoGenerator

logger = logging.getLogger(__name__)

ARENA_URL = "https://arena.ai"


@dataclass
class TempInbox:
    """Temporary inbox credentials for mail.tm API."""

    address: str
    password: str
    token: str


class TempMailClient:
    """Minimal mail.tm client for temporary inbox lifecycle and OTP/link retrieval."""

    def __init__(self, base_url: str = "https://api.mail.tm"):
        self.base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})

    def _request(self, method: str, path: str, token: str = "", **kwargs):
        headers = kwargs.pop("headers", {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        resp = self._session.request(
            method, f"{self.base_url}{path}", headers=headers, timeout=30, **kwargs
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"mail.tm {method} {path} failed ({resp.status_code}): {resp.text[:200]}"
            )
        if not resp.text:
            return {}
        return resp.json()

    def create_inbox(self) -> TempInbox:
        """Create and authenticate a new temp inbox."""
        domains_data = self._request("GET", "/domains?page=1")
        members = domains_data.get("hydra:member", [])
        if not members:
            raise RuntimeError("No temp-mail domains available")

        domain = members[0]["domain"]
        local = "arena" + "".join(
            random.choices(string.ascii_lowercase + string.digits, k=10)
        )
        address = f"{local}@{domain}"
        password = "Ar_" + "".join(
            random.choices(string.ascii_letters + string.digits, k=14)
        )

        self._request("POST", "/accounts", json={"address": address, "password": password})
        token_data = self._request(
            "POST", "/token", json={"address": address, "password": password}
        )
        token = token_data.get("token", "")
        if not token:
            raise RuntimeError("Failed to get temp-mail auth token")

        logger.info("Created temp inbox: %s", address)
        return TempInbox(address=address, password=password, token=token)

    def wait_for_verification(
        self, inbox: TempInbox, timeout_s: int = 240, poll_s: int = 5
    ) -> Optional[dict]:
        """Poll inbox for an OTP code (6 digits) or a verification link.

        Returns a dict ``{"type": "code"|"link", "value": str}`` or None.
        """
        code_re = re.compile(r"\b(\d{6})\b")
        link_re = re.compile(
            r"https?://[^\s\"'<>]+(?:verify|confirm|activate)[^\s\"'<>]*", re.I
        )
        deadline = time.time() + timeout_s
        seen_ids: set = set()

        while time.time() < deadline:
            data = self._request("GET", "/messages?page=1", token=inbox.token)
            messages = data.get("hydra:member", [])
            for msg in messages:
                msg_id = msg.get("id")
                if not msg_id or msg_id in seen_ids:
                    continue
                seen_ids.add(msg_id)
                full = self._request("GET", f"/messages/{msg_id}", token=inbox.token)
                text = " ".join(
                    [
                        str(full.get("subject", "")),
                        str(full.get("intro", "")),
                        str(full.get("text", "")),
                        str(full.get("html", "")),
                    ]
                )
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


class ArenaAccountBootstrapper:
    """Create and save multiple arena.ai accounts backed by temp mail inboxes."""

    def __init__(self, account_manager: AccountManager, generator: ChromeVideoGenerator):
        self.account_manager = account_manager
        self.generator = generator
        self.temp_mail = TempMailClient()

    def bootstrap_accounts(self, count: int, name_prefix: str = "arena_auto") -> list[str]:
        """Provision ``count`` arena.ai accounts and store their cookies."""
        created: list[str] = []
        self.generator.start_browser()

        for _ in range(max(0, count)):
            account_name = self.account_manager.next_auto_name(name_prefix)
            logger.info("Provisioning arena.ai account: %s", account_name)

            try:
                inbox = self.temp_mail.create_inbox()
            except Exception as e:
                logger.error("Temp-mail creation failed for %s: %s", account_name, e)
                continue

            signup_password = "Arena_" + "".join(
                random.choices(string.ascii_letters + string.digits, k=16)
            )
            try:
                ok = self._signup_and_verify(inbox.address, signup_password, inbox)
                if not ok:
                    logger.warning(
                        "Signup flow did not complete for %s", account_name
                    )
                    continue

                cookies = self.generator.get_auth_cookies()
                if not cookies:
                    # Grab all cookies for arena.ai if no named auth cookies exist
                    try:
                        cookies = self.generator._ctx.cookies([ARENA_URL])
                    except Exception:
                        pass

                if not cookies:
                    logger.warning("No auth cookies captured for %s", account_name)
                    continue

                if self.account_manager.add_account(account_name, cookies):
                    created.append(account_name)
                    logger.info(
                        "Saved new reusable arena.ai account: %s", account_name
                    )
                else:
                    logger.warning(
                        "Failed saving account cookies for %s", account_name
                    )
            except Exception as e:
                logger.exception(
                    "Account bootstrap failed for %s: %s", account_name, e
                )

        return created

    def _signup_and_verify(self, email: str, password: str, inbox: TempInbox) -> bool:
        """Sign up on arena.ai, verify email, and confirm login."""
        self.generator.ensure_browser()
        page = self.generator._page
        ctx = self.generator._ctx

        ctx.clear_cookies()
        page.goto(ARENA_URL, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(2)

        if not self._open_signup(page):
            logger.warning("Could not open signup form for %s — trying direct URL", email)
            # Try navigating to common signup paths
            for path in ["/signup", "/register", "/auth/signup"]:
                try:
                    page.goto(f"{ARENA_URL}{path}", wait_until="domcontentloaded", timeout=20_000)
                    time.sleep(2)
                    body = (page.inner_text("body") or "").lower()
                    if "email" in body or "password" in body:
                        break
                except Exception:
                    continue
            else:
                logger.warning("Could not reach signup page for %s", email)
                return False

        if not self._fill_signup_form(page, email, password):
            logger.warning("Could not fill signup form for %s", email)
            return False

        verification = self.temp_mail.wait_for_verification(inbox, timeout_s=240, poll_s=5)

        if not verification:
            logger.warning("No verification email received for %s", email)
            # Try proceeding anyway — some services log in automatically after signup
        elif verification["type"] == "code":
            logger.info("Submitting OTP code for %s", email)
            self._submit_otp_code(page, verification["value"])
        else:
            logger.info("Opening verification link for %s", email)
            page.goto(verification["value"], wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)

        time.sleep(2)

        if self._is_logged_in(page):
            logger.info("Logged in after signup/verification for %s", email)
            return self._ensure_on_video(page)

        # Explicit login attempt
        logger.info("Attempting explicit login for %s", email)
        if not self._do_login(page, email, password):
            logger.warning("Login flow failed for %s", email)
            return False

        time.sleep(3)
        if not self._is_logged_in(page):
            logger.warning("Still not logged in for %s", email)
            return False

        return self._ensure_on_video(page)

    @staticmethod
    def _open_signup(page) -> bool:
        """Click the signup / create account button on arena.ai."""
        selectors = [
            'button:has-text("Sign up")',
            'a:has-text("Sign up")',
            'button:has-text("Create account")',
            'a:has-text("Create account")',
            'button:has-text("Get started")',
            'a:has-text("Get started")',
            '[role="button"]:has-text("Sign up")',
            'button:has-text("Register")',
            'a:has-text("Register")',
        ]
        for sel in selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    time.sleep(1.5)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _fill_signup_form(page, email: str, password: str) -> bool:
        """Fill in arena.ai signup form fields."""

        def _fill_first(selectors, value):
            for sel in selectors:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.fill(value)
                        return True
                except Exception:
                    continue
            return False

        email_ok = _fill_first(
            [
                'input[type="email"]',
                'input[name="email"]',
                'input[autocomplete="email"]',
                'input[placeholder*="email" i]',
                'input[placeholder*="mail" i]',
            ],
            email,
        )
        password_ok = _fill_first(
            [
                'input[type="password"]',
                'input[name="password"]',
                'input[autocomplete="new-password"]',
                'input[placeholder*="password" i]',
            ],
            password,
        )

        if not (email_ok and password_ok):
            return False

        time.sleep(0.5)
        submit_selectors = [
            'button[type="submit"]',
            'button:has-text("Continue")',
            'button:has-text("Sign up")',
            'button:has-text("Create")',
            'button:has-text("Register")',
            'button:has-text("Next")',
        ]
        for sel in submit_selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible() and btn.is_enabled():
                    btn.click()
                    time.sleep(1.5)
                    return True
            except Exception:
                continue

        try:
            page.keyboard.press("Enter")
            time.sleep(1.5)
            return True
        except Exception:
            return False

    @staticmethod
    def _submit_otp_code(page, code: str):
        """Enter the OTP verification code."""
        # Split OTP inputs (one char each)
        try:
            otp_inputs = page.query_selector_all(
                'input[inputmode="numeric"], input[autocomplete="one-time-code"]'
            )
            if len(otp_inputs) >= len(code):
                for i, ch in enumerate(code[: len(otp_inputs)]):
                    otp_inputs[i].fill(ch)
                time.sleep(0.5)
                for sel in [
                    'button[type="submit"]',
                    'button:has-text("Verify")',
                    'button:has-text("Confirm")',
                    'button:has-text("Continue")',
                ]:
                    try:
                        btn = page.query_selector(sel)
                        if btn and btn.is_visible() and btn.is_enabled():
                            btn.click()
                            time.sleep(2)
                            return
                    except Exception:
                        continue
                return
        except Exception:
            pass

        # Single code input fallback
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
                    break
            except Exception:
                continue

        for sel in [
            'button[type="submit"]',
            'button:has-text("Verify")',
            'button:has-text("Confirm")',
            'button:has-text("Continue")',
        ]:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible() and btn.is_enabled():
                    btn.click()
                    time.sleep(2)
                    return
            except Exception:
                continue

        try:
            page.keyboard.press("Enter")
        except Exception:
            pass
        time.sleep(2)

    @staticmethod
    def _do_login(page, email: str, password: str) -> bool:
        """Perform an explicit arena.ai login with email/password."""
        # Try common login paths
        for login_path in ["/login", "/signin", "/auth/login", ""]:
            try:
                page.goto(
                    f"{ARENA_URL}{login_path}", wait_until="domcontentloaded", timeout=20_000
                )
                time.sleep(2)
                body = (page.inner_text("body") or "").lower()
                if "email" in body or "password" in body or "sign in" in body or "log in" in body:
                    break
            except Exception:
                continue

        def _fill(selectors, value):
            for sel in selectors:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.fill(value)
                        return True
                except Exception:
                    continue
            return False

        _fill(
            [
                'input[type="email"]',
                'input[name="email"]',
                'input[placeholder*="email" i]',
            ],
            email,
        )
        _fill(
            [
                'input[type="password"]',
                'input[name="password"]',
                'input[placeholder*="password" i]',
            ],
            password,
        )

        for sel in [
            'button[type="submit"]',
            'button:has-text("Sign in")',
            'button:has-text("Log in")',
            'button:has-text("Continue")',
        ]:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible() and btn.is_enabled():
                    btn.click()
                    time.sleep(3)
                    return True
            except Exception:
                continue

        try:
            page.keyboard.press("Enter")
            time.sleep(3)
            return True
        except Exception:
            return False

    @staticmethod
    def _is_logged_in(page) -> bool:
        """Check whether the current page indicates an authenticated session."""
        url = (page.url or "").lower()
        if any(k in url for k in ["/login", "/signin", "/auth/", "/register", "/signup"]):
            return False

        body = ""
        try:
            body = (page.inner_text("body") or "")[:1000].lower()
        except Exception:
            pass

        if "log in" in body or "sign in" in body or "create account" in body:
            return False

        return True

    @staticmethod
    def _ensure_on_video(page) -> bool:
        """Navigate to /video and confirm the page is accessible."""
        try:
            page.goto(f"{ARENA_URL}/video", wait_until="domcontentloaded", timeout=30_000)
            time.sleep(2)
            url = (page.url or "").lower()
            body = (page.inner_text("body") or "").lower()
            if "log in" in body or "sign in" in body:
                logger.warning("Redirected to login from /video — not fully authenticated")
                return False
            logger.info("Successfully reached /video (URL: %s)", page.url)
            return True
        except Exception as e:
            logger.warning("Could not navigate to /video: %s", e)
            return False
