"""
grok_account_creator.py — Automated Grok/X account creation using temp mail.

Workflow:
  1. Create a temporary email address via the mail.tm free API.
  2. Open X.com (Twitter) signup flow in a CamoufFox browser.
  3. Fill in registration details (name, email, date of birth).
  4. Solve any captcha using Capsolver (free tier) or audio-bypass fallback.
  5. Read the verification code from the temp mailbox.
  6. Complete account setup and navigate to grok.com.
  7. Save the resulting session cookies via AccountManager.

Usage (CLI):
    python main.py --create-account my_grok1
    python main.py --create-account my_grok2 --captcha-key <CAPSOLVER_KEY>
    # CAPSOLVER_API_KEY env var is also read automatically.

Free captcha solving:
    - Capsolver (https://capsolver.com) provides 500 free token credits/day.
    - Set CAPSOLVER_API_KEY or pass --captcha-key to enable automatic solving.
    - Without an API key, the script pauses and asks you to solve manually.
"""

import os
import random
import string
import time
import logging
from pathlib import Path
from typing import Optional, TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from pipeline.account_manager import AccountManager

logger = logging.getLogger(__name__)

# ── mail.tm API ──────────────────────────────────────────────────────
MAILTM_API = "https://api.mail.tm"

# ── X.com URLs ───────────────────────────────────────────────────────
TWITTER_SIGNUP_URL = "https://x.com/i/flow/signup"
TWITTER_HOME_URL = "https://x.com/home"

# ── Grok URL ─────────────────────────────────────────────────────────
GROK_URL = "https://grok.com"

# ── Auth cookie names (same as account_manager.py) ───────────────────
AUTH_COOKIE_NAMES = {
    "sso", "sso-rw", "x-userid",
    "x-anonuserid", "x-challenge",
    "x-signature", "cf_clearance",
}


# ═══════════════════════════════════════════════════════════════════
# Temporary Email via mail.tm
# ═══════════════════════════════════════════════════════════════════

class TempMailClient:
    """
    Free temporary email using the mail.tm REST API.

    Docs: https://docs.mail.tm
    """

    def __init__(self):
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        self.address: str = ""
        self.password: str = ""
        self._token: str = ""
        self._account_id: str = ""

    # ── Public helpers ───────────────────────────────────────────

    def create(self) -> str:
        """
        Create a new temporary mailbox.

        Returns:
            The full email address (e.g. abc123@domain.tld).
        """
        domain = self._get_domain()
        local = _random_word(10)
        self.address = f"{local}@{domain}"
        self.password = _random_word(16)

        resp = self._session.post(
            f"{MAILTM_API}/accounts",
            json={"address": self.address, "password": self.password},
            timeout=15,
        )
        resp.raise_for_status()
        self._account_id = resp.json().get("id", "")

        # Obtain JWT token
        self._authenticate()
        logger.info("Temp email created: %s", self.address)
        return self.address

    def wait_for_code(
        self,
        subject_hint: str = "",
        timeout: int = 120,
        poll: int = 5,
    ) -> str:
        """
        Poll the inbox until a message arrives and extract a 6-digit code.

        Args:
            subject_hint: Substring to filter by subject (optional).
            timeout: Max seconds to wait.
            poll: Seconds between polls.

        Returns:
            The 6-digit verification code, or "" on timeout.
        """
        import re
        deadline = time.time() + timeout
        logger.info("Waiting for verification email (up to %ds)…", timeout)
        while time.time() < deadline:
            time.sleep(poll)
            msgs = self._list_messages()
            for msg in msgs:
                subj = msg.get("subject", "")
                if subject_hint and subject_hint.lower() not in subj.lower():
                    continue
                body = self._get_message_body(msg.get("id", ""))
                # Find 6-digit verification code (standard for X.com/Twitter)
                m = re.search(r"\b(\d{6})\b", body)
                if m:
                    code = m.group(1)
                    logger.info("Verification code found: %s", code)
                    return code
        logger.warning("Timed out waiting for verification email")
        return ""

    # ── Private helpers ──────────────────────────────────────────

    def _get_domain(self) -> str:
        resp = self._session.get(f"{MAILTM_API}/domains", timeout=10)
        resp.raise_for_status()
        domains = resp.json().get("hydra:member", [])
        if not domains:
            raise RuntimeError("mail.tm returned no available domains")
        return domains[0]["domain"]

    def _authenticate(self):
        resp = self._session.post(
            f"{MAILTM_API}/token",
            json={"address": self.address, "password": self.password},
            timeout=10,
        )
        resp.raise_for_status()
        self._token = resp.json().get("token", "")
        self._session.headers["Authorization"] = f"Bearer {self._token}"

    def _list_messages(self) -> list:
        try:
            resp = self._session.get(
                f"{MAILTM_API}/messages",
                params={"page": 1},
                timeout=10,
            )
            if resp.ok:
                return resp.json().get("hydra:member", [])
        except Exception as e:
            logger.debug("mail.tm list error: %s", e)
        return []

    def _get_message_body(self, msg_id: str) -> str:
        try:
            resp = self._session.get(
                f"{MAILTM_API}/messages/{msg_id}",
                timeout=10,
            )
            if resp.ok:
                data = resp.json()
                return data.get("text", "") or data.get("html", "") or ""
        except Exception as e:
            logger.debug("mail.tm get message error: %s", e)
        return ""


# ═══════════════════════════════════════════════════════════════════
# Captcha Solving (free Capsolver tier + manual fallback)
# ═══════════════════════════════════════════════════════════════════

class CaptchaSolver:
    """
    Solve captchas using Capsolver's free API tier.

    Capsolver: https://capsolver.com (500 free credits/day)
    Set CAPSOLVER_API_KEY env var or pass api_key to enable auto-solving.
    Without a key, the solver pauses and asks the user to solve manually.
    """

    CAPSOLVER_API = "https://api.capsolver.com"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key or os.environ.get("CAPSOLVER_API_KEY", "")

    # ── reCAPTCHA v2 ────────────────────────────────────────────

    def solve_recaptcha_v2(self, page_url: str, site_key: str) -> str:
        """
        Solve a reCAPTCHA v2 invisible/checkbox challenge.

        Returns:
            The g-recaptcha-response token string, or "" on failure.
        """
        if not self.api_key:
            return self._manual_captcha_prompt("reCAPTCHA v2", page_url)

        task = {
            "type": "ReCaptchaV2TaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
        }
        return self._submit_and_poll(task)

    # ── FunCaptcha (Arkose Labs) ─────────────────────────────────

    def solve_funcaptcha(self, page_url: str, public_key: str, service_url: str = "") -> str:
        """
        Solve a FunCaptcha (Arkose Labs) challenge — used by X.com.

        Returns:
            The token string, or "" on failure.
        """
        if not self.api_key:
            return self._manual_captcha_prompt("FunCaptcha (Arkose Labs)", page_url)

        task: dict = {
            "type": "FunCaptchaTaskProxyless",
            "websiteURL": page_url,
            "websitePublicKey": public_key,
        }
        if service_url:
            task["funcaptchaApiJSSubdomain"] = service_url
        return self._submit_and_poll(task)

    # ── hCaptcha ─────────────────────────────────────────────────

    def solve_hcaptcha(self, page_url: str, site_key: str) -> str:
        """
        Solve an hCaptcha challenge.

        Returns:
            The h-captcha-response token, or "" on failure.
        """
        if not self.api_key:
            return self._manual_captcha_prompt("hCaptcha", page_url)

        task = {
            "type": "HCaptchaTaskProxyless",
            "websiteURL": page_url,
            "websiteKey": site_key,
        }
        return self._submit_and_poll(task)

    # ── Private helpers ──────────────────────────────────────────

    def _submit_and_poll(self, task: dict, timeout: int = 120) -> str:
        """Submit task to Capsolver and poll for the result."""
        try:
            # Create task
            create_resp = requests.post(
                f"{self.CAPSOLVER_API}/createTask",
                json={"clientKey": self.api_key, "task": task},
                timeout=15,
            )
            create_resp.raise_for_status()
            result = create_resp.json()
            if result.get("errorId"):
                logger.error("Capsolver create task error: %s", result.get("errorDescription"))
                return ""

            task_id = result.get("taskId")
            if not task_id:
                logger.error("Capsolver did not return a taskId")
                return ""

            logger.info("Capsolver task created: %s", task_id)

            # Poll for result
            deadline = time.time() + timeout
            while time.time() < deadline:
                time.sleep(5)
                poll_resp = requests.post(
                    f"{self.CAPSOLVER_API}/getTaskResult",
                    json={"clientKey": self.api_key, "taskId": task_id},
                    timeout=15,
                )
                poll_resp.raise_for_status()
                poll_data = poll_resp.json()

                status = poll_data.get("status", "")
                if status == "ready":
                    solution = poll_data.get("solution", {})
                    token = (
                        solution.get("gRecaptchaResponse")
                        or solution.get("token")
                        or solution.get("userAgent", "")
                    )
                    if token:
                        logger.info("Capsolver solved captcha ✅")
                        return token
                    logger.warning("Capsolver ready but no token in solution: %s", solution)
                    return ""
                elif status == "failed":
                    logger.error("Capsolver task failed: %s", poll_data.get("errorDescription"))
                    return ""

            logger.error("Capsolver timed out after %ds", timeout)
            return ""

        except Exception as e:
            logger.error("Capsolver error: %s", e)
            return ""

    def _manual_captcha_prompt(self, captcha_type: str, page_url: str) -> str:
        """
        Pause and ask the user to solve the captcha manually.

        Returns "" because the browser page itself is updated by the user.
        """
        print(f"\n{'=' * 60}")
        print(f"🔐 CAPTCHA REQUIRED: {captcha_type}")
        print(f"   URL: {page_url}")
        print(f"   Please solve the captcha in the browser window.")
        print(f"   Tip: Set CAPSOLVER_API_KEY for automatic solving.")
        print(f"   Press ENTER here after you've solved the captcha...")
        print(f"{'=' * 60}")
        try:
            input()
        except (EOFError, KeyboardInterrupt):
            pass
        return ""


# ═══════════════════════════════════════════════════════════════════
# Grok Account Creator
# ═══════════════════════════════════════════════════════════════════

class GrokAccountCreator:
    """
    Automate Grok/X account creation using a temporary email address.

    Steps:
      1. Get a free temp email via mail.tm.
      2. Open X.com signup in CamoufFox.
      3. Fill out the registration form.
      4. Handle captcha (Capsolver auto or manual fallback).
      5. Enter the email verification code from the temp inbox.
      6. Set a password and complete setup.
      7. Navigate to grok.com and save the session cookies.
    """

    def __init__(
        self,
        account_name: str,
        capsolver_api_key: str = "",
        headless: bool = False,
        grok_url: str = GROK_URL,
    ):
        self.account_name = account_name
        self.grok_url = grok_url
        self.headless = headless
        self._solver = CaptchaSolver(api_key=capsolver_api_key)
        self._mail = TempMailClient()
        self._ctx = None
        self._page = None
        self._camoufox = None

        from pipeline.config import PROJECT_ROOT
        self._project_root = PROJECT_ROOT
        self._data_dir = (
            PROJECT_ROOT / "credentials" / "camoufox_data" / "grok" / f"account_{account_name}"
        )
        self._data_dir.mkdir(parents=True, exist_ok=True)

    # ── Public entry point ───────────────────────────────────────

    def create_and_save(self, account_manager: "AccountManager") -> bool:
        """
        Full workflow: create account and save to AccountManager.

        Args:
            account_manager: Existing AccountManager instance.

        Returns:
            True on success, False on failure.
        """
        try:
            email = self._mail.create()
            logger.info("Using temp email: %s", email)
            print(f"\n📧  Temp email: {email}")

            self._start_browser()
            success = self._run_signup_flow(email)
            if not success:
                logger.error("Signup flow failed for account '%s'", self.account_name)
                return False

            cookies = self._extract_grok_cookies()
            if not cookies:
                logger.error("No Grok auth cookies after signup — account '%s'", self.account_name)
                return False

            saved = account_manager.add_account(self.account_name, cookies)
            if saved:
                print(f"✅  Account '{self.account_name}' created and saved!")
                logger.info("Account '%s' saved with %d cookies", self.account_name, len(cookies))
            return saved

        except Exception as e:
            logger.exception("create_and_save error: %s", e)
            return False
        finally:
            self._stop_browser()

    # ── Browser helpers ──────────────────────────────────────────

    def _start_browser(self):
        try:
            from camoufox.sync_api import Camoufox
        except ImportError:
            raise RuntimeError(
                "CamoufFox not installed. Run: pip install camoufox[geoip] && camoufox fetch"
            )

        # Remove stale lock
        lock = self._data_dir / ".parentlock"
        if lock.exists():
            try:
                lock.unlink()
            except Exception:
                pass

        if not self.headless and not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        self._camoufox = Camoufox(
            persistent_context=True,
            user_data_dir=str(self._data_dir),
            headless=self.headless,
            humanize=True,
            disable_coop=True,
            locale="en-US",
            i_know_what_im_doing=True,
            window=(1280, 720),
        )
        self._ctx = self._camoufox.__enter__()
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        logger.info("Browser started for account creation")

    def _stop_browser(self):
        if self._camoufox:
            try:
                self._camoufox.__exit__(None, None, None)
            except Exception:
                pass
            self._camoufox = None
            self._ctx = None
            self._page = None

    # ── Signup flow ──────────────────────────────────────────────

    def _run_signup_flow(self, email: str) -> bool:
        """
        Navigate the X.com signup flow.

        Returns True if signup appeared to succeed (user is on X home or Grok).
        """
        page = self._page
        name = _random_name()
        birth_year = str(random.randint(1985, 2000))
        birth_month = str(random.randint(1, 12))
        birth_day = str(random.randint(1, 28))
        password = _random_password()

        print(f"👤  Display name: {name}")

        try:
            # Step 1: Navigate to X.com signup
            logger.info("Opening X.com signup…")
            page.goto(TWITTER_SIGNUP_URL, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)

            # Step 2: Fill "Create your account" form
            self._fill_signup_form(page, name, email, birth_month, birth_day, birth_year)

            # Step 3: Next button
            self._click_next(page)
            time.sleep(2)

            # Step 4: Handle captcha if present
            self._handle_captcha(page)
            time.sleep(2)

            # Step 5: Another "Next" (customisation step) — may or may not appear
            self._click_next(page)
            time.sleep(2)

            # Step 6: Wait for verification code email
            print("⏳  Waiting for verification email…")
            code = self._mail.wait_for_code(subject_hint="verification", timeout=120)
            if not code:
                # Try without subject filter
                code = self._mail.wait_for_code(timeout=60)
            if not code:
                print("   ⚠️  No code received — please enter it manually in the browser.")
                try:
                    code = input("   Enter verification code: ").strip()
                except (EOFError, KeyboardInterrupt):
                    code = ""

            if code:
                self._enter_verification_code(page, code)
                time.sleep(2)

            # Step 7: Set password
            self._enter_password(page, password)
            time.sleep(2)
            self._click_next(page)
            time.sleep(3)

            # Step 8: Skip optional steps (profile photo etc.)
            self._skip_optional_steps(page)
            time.sleep(2)

            # Check if we reached X home (use proper URL parsing to avoid substring false-matches)
            from urllib.parse import urlparse
            parsed = urlparse(page.url)
            host = parsed.netloc.lower().lstrip("www.")
            if "home" in parsed.path.lower() or host in ("x.com", "twitter.com"):
                logger.info("X.com signup complete — on URL: %s", page.url)
                # Navigate to Grok to capture Grok auth cookies
                page.goto(self.grok_url, wait_until="domcontentloaded", timeout=60_000)
                time.sleep(5)
                return True

            logger.warning("Unexpected URL after signup: %s", page.url)
            # Still try to continue
            page.goto(self.grok_url, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(5)
            return True

        except Exception as e:
            logger.error("Signup flow error: %s", e)
            return False

    # ── Form helpers ─────────────────────────────────────────────

    def _fill_signup_form(self, page, name: str, email: str, month: str, day: str, year: str):
        """Fill the X.com 'Create your account' step."""
        time.sleep(2)

        # Name field
        for sel in ['input[name="name"]', 'input[autocomplete="name"]', 'input[placeholder*="name" i]']:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(name)
                time.sleep(0.5)
                break

        # Email field
        for sel in ['input[name="email"]', 'input[type="email"]', 'input[autocomplete="email"]']:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(email)
                time.sleep(0.5)
                break

        # Date of birth selectors (dropdowns or inputs)
        self._fill_date_of_birth(page, month, day, year)

        logger.info("Filled signup form: name=%s, email=%s", name, email)

    def _fill_date_of_birth(self, page, month: str, day: str, year: str):
        """Fill date-of-birth fields (handles select dropdowns and text inputs)."""
        try:
            # Month select
            month_sel = page.query_selector('select[id*="month" i], select[name*="month" i]')
            if month_sel:
                month_sel.select_option(value=month)

            # Day select
            day_sel = page.query_selector('select[id*="day" i], select[name*="day" i]')
            if day_sel:
                day_sel.select_option(value=day)

            # Year select
            year_sel = page.query_selector('select[id*="year" i], select[name*="year" i]')
            if year_sel:
                year_sel.select_option(value=year)

        except Exception as e:
            logger.debug("DOB select error: %s", e)

    def _click_next(self, page, retries: int = 3):
        """Click a 'Next' or 'Sign up' button if present."""
        btn_texts = ["Next", "Sign up", "Continue", "Weiter", "Suivant"]
        for _ in range(retries):
            for text in btn_texts:
                for sel in [
                    f'[role="button"]:has-text("{text}")',
                    f'button:has-text("{text}")',
                    f'[data-testid*="next" i]',
                    f'[data-testid*="signup" i]',
                ]:
                    try:
                        btn = page.query_selector(sel)
                        if btn and btn.is_visible() and btn.is_enabled():
                            btn.click()
                            time.sleep(1)
                            return
                    except Exception:
                        pass
            time.sleep(1)

    def _handle_captcha(self, page):
        """Detect and solve captcha challenges on the current page."""
        # Check for Arkose FunCaptcha (X.com default)
        arkose_frame = page.query_selector('iframe[src*="arkoselabs"], iframe[src*="funcaptcha"]')
        if arkose_frame:
            logger.info("FunCaptcha detected")
            print("🧩  FunCaptcha (Arkose) detected — attempting to solve…")
            # Allow overriding the X.com FunCaptcha public key via environment variable
            public_key = os.environ.get(
                "XCOM_FUNCAPTCHA_KEY",
                "2CB16598-CB82-4CF7-B332-5990DB66F3AB",  # X.com default public key
            )
            token = self._solver.solve_funcaptcha(
                page_url=page.url,
                public_key=public_key,
                service_url="https://client-api.arkoselabs.com",
            )
            if token:
                self._inject_funcaptcha_token(page, token)
            return

        # Check for reCAPTCHA
        recaptcha_frame = page.query_selector('iframe[src*="recaptcha"]')
        if recaptcha_frame:
            logger.info("reCAPTCHA detected")
            print("🧩  reCAPTCHA detected — attempting to solve…")
            site_key = self._extract_recaptcha_sitekey(page)
            if site_key:
                token = self._solver.solve_recaptcha_v2(page.url, site_key)
                if token:
                    self._inject_recaptcha_token(page, token)
            return

        # Check for hCaptcha
        hcaptcha_frame = page.query_selector('iframe[src*="hcaptcha"]')
        if hcaptcha_frame:
            logger.info("hCaptcha detected")
            print("🧩  hCaptcha detected — attempting to solve…")
            site_key = page.get_attribute('[data-hcaptcha-sitekey]', 'data-hcaptcha-sitekey') or ""
            if site_key:
                token = self._solver.solve_hcaptcha(page.url, site_key)
                if token:
                    self._inject_hcaptcha_token(page, token)
            return

    def _extract_recaptcha_sitekey(self, page) -> str:
        try:
            key = page.get_attribute('.g-recaptcha', 'data-sitekey') or ""
            if not key:
                key = page.evaluate(
                    "() => document.querySelector('[data-sitekey]')?.dataset?.sitekey || ''"
                )
            return key or ""
        except Exception:
            return ""

    def _inject_funcaptcha_token(self, page, token: str):
        try:
            page.evaluate("""
                (token) => {
                    const inp = document.querySelector('input[name="fc-token"]');
                    if (inp) inp.value = token;
                }
            """, token)
        except Exception as e:
            logger.debug("FunCaptcha token injection error: %s", e)

    def _inject_recaptcha_token(self, page, token: str):
        try:
            page.evaluate("""
                (token) => {
                    const textarea = document.querySelector('#g-recaptcha-response');
                    if (textarea) {
                        textarea.value = token;
                        textarea.style.display = 'block';
                    }
                    if (window.___grecaptcha_cfg) {
                        const id = Object.keys(window.___grecaptcha_cfg.clients)[0];
                        const cb = window.___grecaptcha_cfg.clients[id]?.V?.V?.callback;
                        if (typeof cb === 'function') cb(token);
                    }
                }
            """, token)
        except Exception as e:
            logger.debug("reCAPTCHA token injection error: %s", e)

    def _inject_hcaptcha_token(self, page, token: str):
        try:
            page.evaluate("""
                (token) => {
                    const textarea = document.querySelector('[name="h-captcha-response"]');
                    if (textarea) textarea.value = token;
                }
            """, token)
        except Exception as e:
            logger.debug("hCaptcha token injection error: %s", e)

    def _enter_verification_code(self, page, code: str):
        """Type the email verification code into the appropriate input."""
        for sel in [
            'input[name="verification_code"]',
            'input[name="code"]',
            'input[autocomplete="one-time-code"]',
            'input[inputmode="numeric"]',
            'input[type="text"]',
        ]:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(code)
                time.sleep(0.5)
                self._click_next(page)
                logger.info("Entered verification code: %s", code)
                return
        logger.warning("Could not find verification code input")

    def _enter_password(self, page, password: str):
        """Enter a password in the password setup step."""
        for sel in [
            'input[name="password"]',
            'input[type="password"]',
        ]:
            el = page.query_selector(sel)
            if el and el.is_visible():
                el.fill(password)
                time.sleep(0.5)
                logger.info("Password entered")
                return
        logger.warning("Could not find password input")

    def _skip_optional_steps(self, page, max_skips: int = 6):
        """Click Skip/Not now on optional profile setup steps."""
        skip_texts = ["Skip for now", "Skip", "Not now", "Maybe later"]
        for _ in range(max_skips):
            skipped = False
            for text in skip_texts:
                for sel in [
                    f'[role="button"]:has-text("{text}")',
                    f'button:has-text("{text}")',
                ]:
                    try:
                        btn = page.query_selector(sel)
                        if btn and btn.is_visible():
                            btn.click()
                            time.sleep(1)
                            skipped = True
                            break
                    except Exception:
                        pass
                if skipped:
                    break
            if not skipped:
                break

    # ── Cookie extraction ────────────────────────────────────────

    def _extract_grok_cookies(self) -> list[dict]:
        """Extract Grok auth cookies from the current browser context."""
        if not self._ctx:
            return []
        try:
            all_cookies = self._ctx.cookies([self.grok_url, "https://x.com"])
            auth_cookies = [
                {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", ".grok.com"),
                    "path": c.get("path", "/"),
                    "sameSite": c.get("sameSite", "None"),
                    "secure": c.get("secure", True),
                    **({"expires": c["expires"]} if c.get("expires") else {}),
                }
                for c in all_cookies
                if c.get("name") in AUTH_COOKIE_NAMES
            ]
            logger.info(
                "Extracted %d auth cookies for account '%s'",
                len(auth_cookies), self.account_name,
            )
            return auth_cookies
        except Exception as e:
            logger.error("Cookie extraction error: %s", e)
            return []


# ═══════════════════════════════════════════════════════════════════
# Utility helpers
# ═══════════════════════════════════════════════════════════════════

def _random_word(length: int) -> str:
    """Generate a random lowercase alphanumeric string."""
    chars = string.ascii_lowercase + string.digits
    return "".join(random.choices(chars, k=length))


def _random_name() -> str:
    """Generate a plausible display name."""
    first_names = [
        "Alex", "Jordan", "Morgan", "Taylor", "Casey",
        "Riley", "Drew", "Avery", "Blake", "Cameron",
        "Dakota", "Emery", "Finley", "Harley", "Jamie",
    ]
    last_names = [
        "Smith", "Johnson", "Williams", "Brown", "Jones",
        "Garcia", "Miller", "Davis", "Wilson", "Anderson",
        "Thomas", "Moore", "Martin", "Lee", "Thompson",
    ]
    return f"{random.choice(first_names)} {random.choice(last_names)}"


def _random_password(length: int = 16) -> str:
    """Generate a strong random password."""
    chars = string.ascii_letters + string.digits + "!@#$%"
    pwd = (
        random.choice(string.ascii_uppercase)
        + random.choice(string.ascii_lowercase)
        + random.choice(string.digits)
        + random.choice("!@#$%")
        + "".join(random.choices(chars, k=length - 4))
    )
    return "".join(random.sample(pwd, len(pwd)))
