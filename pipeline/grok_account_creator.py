"""
grok_account_creator.py — Automated Grok account creation via temporary email.

Uses the free mail.tm API for temporary email addresses and CamoufFox for
browser automation. Includes a free captcha solver that handles audio
challenges using the SpeechRecognition library.

Created accounts are saved via AccountManager for automatic rotation
when the pipeline encounters Grok rate limits.

Usage (CLI):
    python -m pipeline.grok_account_creator create
    python -m pipeline.grok_account_creator create --name my_account
    python -m pipeline.grok_account_creator create --count 3
    python -m pipeline.grok_account_creator list
"""

import json
import logging
import random
import re
import string
import time
from pathlib import Path
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# ── mail.tm API (free, no sign-up required) ──────────────────────────
MAILTM_BASE = "https://api.mail.tm"

# ── X (Twitter) — used for Grok OAuth ───────────────────────────────
X_SIGNUP_URL = "https://x.com/i/flow/signup"
GROK_URL = "https://grok.com"


# ─────────────────────────────────────────────────────────────────────
# Temporary email client — mail.tm
# ─────────────────────────────────────────────────────────────────────

class TempMailClient:
    """
    Free temporary email using the mail.tm API.

    Creates a disposable address, then polls for incoming messages to
    extract verification codes sent during account registration.
    """

    def __init__(self):
        self._session = requests.Session()
        self._session.headers.update({"Content-Type": "application/json"})
        self._account_id: Optional[str] = None
        self._token: Optional[str] = None
        self.address: Optional[str] = None
        self.password: Optional[str] = None

    # ── Setup ────────────────────────────────────────────────────────

    def create_address(self) -> Optional[str]:
        """
        Register a new temporary email address on mail.tm.

        Returns the email address string, or None on failure.
        """
        domain = self._pick_domain()
        if not domain:
            return None

        username = (
            "".join(random.choices(string.ascii_lowercase, k=8))
            + "".join(random.choices(string.digits, k=4))
        )
        self.address = f"{username}@{domain}"
        self.password = self._random_password()

        try:
            resp = self._session.post(
                f"{MAILTM_BASE}/accounts",
                json={"address": self.address, "password": self.password},
                timeout=20,
            )
            resp.raise_for_status()
            self._account_id = resp.json().get("id")
        except Exception as exc:
            logger.error("mail.tm account creation failed: %s", exc)
            return None

        if not self._authenticate():
            return None

        logger.info("Temp email created: %s", self.address)
        return self.address

    def _pick_domain(self) -> Optional[str]:
        try:
            resp = self._session.get(f"{MAILTM_BASE}/domains", timeout=15)
            resp.raise_for_status()
            members = resp.json().get("hydra:member", [])
            if members:
                return members[0]["domain"]
        except Exception as exc:
            logger.error("Failed to fetch mail.tm domains: %s", exc)
        return None

    def _authenticate(self) -> bool:
        try:
            resp = self._session.post(
                f"{MAILTM_BASE}/token",
                json={"address": self.address, "password": self.password},
                timeout=15,
            )
            resp.raise_for_status()
            token = resp.json().get("token")
            self._session.headers.update({"Authorization": f"Bearer {token}"})
            self._token = token
            return True
        except Exception as exc:
            logger.error("mail.tm auth failed: %s", exc)
            return False

    # ── Polling ──────────────────────────────────────────────────────

    def wait_for_code(
        self,
        timeout: int = 120,
        poll_interval: int = 5,
        subject_filter: str = "",
    ) -> Optional[str]:
        """
        Poll the inbox until a verification code arrives.

        Args:
            timeout: Maximum seconds to wait.
            poll_interval: Seconds between inbox checks.
            subject_filter: If set, only consider messages whose subject
                contains this string (case-insensitive).

        Returns:
            The extracted code string, or None if the timeout expires.
        """
        deadline = time.time() + timeout
        seen_ids: set = set()

        while time.time() < deadline:
            try:
                resp = self._session.get(f"{MAILTM_BASE}/messages", timeout=15)
                resp.raise_for_status()
                messages = resp.json().get("hydra:member", [])

                for msg in messages:
                    msg_id = msg.get("id")
                    if msg_id in seen_ids:
                        continue
                    seen_ids.add(msg_id)

                    subject = msg.get("subject", "")
                    if subject_filter and subject_filter.lower() not in subject.lower():
                        continue

                    # Fetch full body
                    full_resp = self._session.get(
                        f"{MAILTM_BASE}/messages/{msg_id}", timeout=15
                    )
                    full_resp.raise_for_status()
                    full_msg = full_resp.json()
                    body = full_msg.get("text", "") or full_msg.get("html", "")
                    code = self._extract_code(body)
                    if code:
                        logger.info("Received verification code: %s", code)
                        return code

            except Exception as exc:
                logger.debug("Inbox poll error: %s", exc)

            time.sleep(poll_interval)

        logger.error("Timed out waiting for verification code")
        return None

    @staticmethod
    def _extract_code(text: str) -> Optional[str]:
        """Pull the first plausible verification code from email body text."""
        # Prefer codes that are explicitly labelled to avoid matching
        # unrelated numbers (phone numbers, dates, order IDs, etc.)
        labelled_patterns = [
            r"(?:code|verification|confirm|otp|pin)[:\s]+([A-Z0-9]{6,8})",
            r"([A-Z0-9]{6,8})\s+(?:is your|as your).*(?:code|otp|pin)",
            r"(?:enter|use|type)[:\s]+([A-Z0-9]{6,8})",
        ]
        for pat in labelled_patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                return m.group(1)

        # Fallback: bare 6-digit code that is NOT preceded or followed
        # by more digits (prevents matching longer numbers like phone/dates)
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", text)
        if m:
            return m.group(1)

        return None

    @staticmethod
    def _random_password(length: int = 16) -> str:
        chars = string.ascii_letters + string.digits + "!@#$%"
        return "".join(random.choices(chars, k=length))


# ─────────────────────────────────────────────────────────────────────
# Free captcha solver — audio challenge via SpeechRecognition
# ─────────────────────────────────────────────────────────────────────

class AudioCaptchaSolver:
    """
    Free hCaptcha / reCAPTCHA solver using the audio challenge.

    Downloads the audio clip provided by the captcha widget and
    transcribes it with the SpeechRecognition library (uses Google's
    free speech-to-text endpoint by default — no API key needed).

    Requirements (installed automatically if missing):
        pip install SpeechRecognition pydub
    """

    def __init__(self, page):
        self._page = page

    def solve(self, timeout: int = 60) -> bool:
        """
        Attempt to solve any captcha present on the current page.

        Returns True if solved (or if no captcha was found), False if
        the attempt failed.
        """
        page = self._page

        # ── hCaptcha ────────────────────────────────────────────────
        try:
            hcaptcha_frame = page.frame_locator('iframe[src*="hcaptcha"]').first
            if hcaptcha_frame:
                return self._solve_hcaptcha(hcaptcha_frame)
        except Exception:
            pass

        # ── reCAPTCHA ────────────────────────────────────────────────
        try:
            recaptcha_frame = page.frame_locator('iframe[src*="recaptcha"]').first
            if recaptcha_frame:
                return self._solve_recaptcha(recaptcha_frame)
        except Exception:
            pass

        return True  # no captcha found — proceed

    # ── hCaptcha ─────────────────────────────────────────────────────

    def _solve_hcaptcha(self, frame) -> bool:
        try:
            # Switch to audio challenge
            for sel in [
                '[aria-label*="audio"]',
                'button.challenge-audio',
                '[title*="audio"]',
            ]:
                try:
                    frame.locator(sel).click(timeout=4_000)
                    time.sleep(1)
                    break
                except Exception:
                    continue

            audio_src = frame.locator("audio").get_attribute("src", timeout=8_000)
            if not audio_src:
                logger.warning("hCaptcha audio src not found")
                return False

            text = self._transcribe(audio_src)
            if not text:
                return False

            frame.locator('input[placeholder*="Type what"]').fill(text, timeout=5_000)
            frame.locator('button[type="submit"]').click(timeout=5_000)
            time.sleep(2)
            logger.info("hCaptcha solved: %s", text)
            return True
        except Exception as exc:
            logger.warning("hCaptcha solver error: %s", exc)
            return False

    # ── reCAPTCHA ────────────────────────────────────────────────────

    def _solve_recaptcha(self, frame) -> bool:
        try:
            # Click the checkbox first
            try:
                frame.locator("#recaptcha-anchor").click(timeout=5_000)
                time.sleep(2)
            except Exception:
                pass

            # Look for audio challenge in the challenge frame
            challenge_frame = self._page.frame_locator(
                'iframe[src*="recaptcha"][src*="bframe"]'
            ).first
            try:
                challenge_frame.locator("#recaptcha-audio-button").click(timeout=5_000)
                time.sleep(2)
            except Exception:
                return False

            audio_src = challenge_frame.locator("#audio-source").get_attribute(
                "src", timeout=8_000
            )
            if not audio_src:
                return False

            text = self._transcribe(audio_src)
            if not text:
                return False

            challenge_frame.locator("#audio-response").fill(text, timeout=5_000)
            challenge_frame.locator("#recaptcha-verify-button").click(timeout=5_000)
            time.sleep(2)
            logger.info("reCAPTCHA solved: %s", text)
            return True
        except Exception as exc:
            logger.warning("reCAPTCHA solver error: %s", exc)
            return False

    # ── Transcription ─────────────────────────────────────────────────

    def _transcribe(self, audio_url: str) -> Optional[str]:
        """Download audio and transcribe using SpeechRecognition (free)."""
        import os
        import tempfile

        try:
            import speech_recognition as sr
        except ImportError:
            logger.warning(
                "SpeechRecognition not installed — run: pip install SpeechRecognition pydub"
            )
            return None

        mp3_path: Optional[str] = None
        wav_path: Optional[str] = None
        try:
            resp = requests.get(audio_url, timeout=30)
            resp.raise_for_status()

            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                f.write(resp.content)
                mp3_path = f.name

            wav_path = mp3_path.replace(".mp3", ".wav")
            try:
                from pydub import AudioSegment
                AudioSegment.from_mp3(mp3_path).export(wav_path, format="wav")
                audio_file = wav_path
            except Exception:
                audio_file = mp3_path  # fall back; sr may handle mp3 on some systems

            recognizer = sr.Recognizer()
            with sr.AudioFile(audio_file) as source:
                audio_data = recognizer.record(source)
            text = recognizer.recognize_google(audio_data)
            logger.info("Transcribed captcha audio: %s", text)
            return text

        except Exception as exc:
            logger.warning("Audio transcription failed: %s", exc)
            return None
        finally:
            for p in (mp3_path, wav_path):
                if p:
                    try:
                        os.unlink(p)
                    except Exception:
                        pass


# ─────────────────────────────────────────────────────────────────────
# Grok account creator
# ─────────────────────────────────────────────────────────────────────

class GrokAccountCreator:
    """
    Create Grok accounts automatically using temporary email addresses.

    Flow:
      1. Obtain a free temp email via mail.tm.
      2. Open CamoufFox (anti-detect browser) and complete X.com signup.
      3. Verify the email address using the code from the temp inbox.
      4. Navigate to grok.com and capture the session cookies.
      5. Save the account via AccountManager for pipeline rotation.

    Usage:
        creator = GrokAccountCreator(account_manager=mgr, project_root=ROOT)
        creator.create_account()
    """

    def __init__(
        self,
        account_manager,
        project_root: Path,
        headless: bool = False,
    ):
        self._account_manager = account_manager
        self._project_root = project_root
        self._headless = headless
        self._data_dir = (
            project_root / "credentials" / "camoufox_data" / "account_creator"
        )
        self._data_dir.mkdir(parents=True, exist_ok=True)

    # ── Public API ───────────────────────────────────────────────────

    def create_account(self, account_name: Optional[str] = None) -> bool:
        """
        Create and save a new Grok account.

        Args:
            account_name: Label for the saved account. Auto-generated when None.

        Returns:
            True on success, False otherwise.
        """
        try:
            from camoufox.sync_api import Camoufox
        except ImportError:
            logger.error("CamoufFox not installed — run: pip install camoufox[geoip]")
            return False

        name = account_name or f"auto_{time.strftime('%Y%m%d_%H%M%S')}"
        logger.info("Creating Grok account: %s", name)
        print(f"\n🤖 Creating Grok account: {name}")

        # Step 1: temporary email
        mail = TempMailClient()
        email = mail.create_address()
        if not email:
            print("❌ Failed to create temporary email address")
            return False
        print(f"   📧 Temp email: {email}")

        # Step 2: CamoufFox browser
        profile_dir = self._data_dir / name
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._remove_lock(profile_dir)

        cam = None
        try:
            cam = Camoufox(
                persistent_context=True,
                user_data_dir=str(profile_dir),
                headless=self._headless,
                humanize=True,
                disable_coop=True,
                locale="en-US",
                i_know_what_im_doing=True,
                window=(1280, 800),
            )
            ctx = cam.__enter__()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            # Step 3: X signup
            ok = self._signup_x(page, email, mail)
            if not ok:
                print("❌ X account signup failed")
                return False

            # Step 4: Navigate to Grok to capture session
            print("   🌐 Opening Grok to capture session cookies…")
            page.goto(GROK_URL, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(6)

            cookies = ctx.cookies(["https://grok.com", "https://x.com"])
            if not cookies:
                print("❌ No session cookies found — account may not be logged in")
                return False

            # Step 5: persist via AccountManager
            saved = self._account_manager.add_account(name, cookies)
            if saved:
                print(f"   ✅ Account '{name}' saved successfully!")
                logger.info("Account '%s' created and saved (%d cookies)", name, len(cookies))
                return True

            print("❌ AccountManager rejected the cookies (no auth cookies found)")
            return False

        except Exception as exc:
            logger.exception("Account creation error: %s", exc)
            print(f"❌ Error: {exc}")
            return False
        finally:
            if cam:
                try:
                    cam.__exit__(None, None, None)
                except Exception:
                    pass

    # ── X.com signup automation ───────────────────────────────────────

    def _signup_x(self, page, email: str, mail: TempMailClient) -> bool:
        """Automate the X.com account creation flow."""
        print("   🐦 Starting X (Twitter) account signup…")

        display_name = self._random_name()
        password = self._random_password()
        birth_year = str(random.randint(1985, 2000))
        birth_month = str(random.randint(1, 12))
        birth_day = str(random.randint(1, 28))
        print(f"   👤 Name: {display_name}")

        try:
            page.goto(X_SIGNUP_URL, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)

            # ── Name field ───────────────────────────────────────────
            name_inp = page.wait_for_selector('input[name="name"]', timeout=15_000)
            name_inp.fill(display_name)
            time.sleep(0.4)

            # ── Email field (switch tab if necessary) ─────────────────
            email_inp = page.query_selector('input[name="email"]')
            if not email_inp:
                for tab_text in ["Use email", "Email"]:
                    tab = page.query_selector(f'[role="tab"]:has-text("{tab_text}")')
                    if tab:
                        tab.click()
                        time.sleep(0.5)
                        break
                email_inp = page.wait_for_selector('input[name="email"]', timeout=10_000)
            email_inp.fill(email)
            time.sleep(0.4)

            # ── Birth date ────────────────────────────────────────────
            for sel, val in [
                ('select[name="month"]', birth_month),
                ('select[name="day"]', birth_day),
                ('select[name="year"]', birth_year),
            ]:
                el = page.query_selector(sel)
                if el:
                    el.select_option(val)
                    time.sleep(0.3)

            # ── Next ──────────────────────────────────────────────────
            if not self._click_next(page):
                return False
            time.sleep(2)

            # ── Solve any captcha ────────────────────────────────────
            solver = AudioCaptchaSolver(page)
            solver.solve()
            time.sleep(1)

            # ── Second Next / "Sign up" ───────────────────────────────
            self._click_next(page)
            time.sleep(2)

            # ── Email verification ────────────────────────────────────
            print("   📬 Waiting for verification email…")
            code = mail.wait_for_code(timeout=120, subject_filter="verif")
            if not code:
                code = mail.wait_for_code(timeout=60)
            if not code:
                print("❌ No verification code received")
                return False
            print(f"   🔑 Verification code: {code}")

            code_inp = page.query_selector(
                'input[name="verification_code"], '
                'input[data-testid="ocfEnterTextTextInput"]'
            )
            if code_inp:
                code_inp.fill(code)
                time.sleep(0.4)
                self._click_next(page)
                time.sleep(2)

            # ── Password ──────────────────────────────────────────────
            try:
                pw_inp = page.wait_for_selector('input[name="password"]', timeout=15_000)
                pw_inp.fill(password)
                time.sleep(0.4)
                self._click_next(page)
                time.sleep(2)
            except Exception:
                pass  # password step may be skipped in some flows

            # ── Skip optional steps ───────────────────────────────────
            for _ in range(6):
                skip = page.query_selector(
                    'button:has-text("Skip"), [data-testid="ocfSignupSkipButton"]'
                )
                if skip and skip.is_visible():
                    try:
                        skip.click()
                        time.sleep(1)
                    except Exception:
                        break
                else:
                    break

            # ── Confirm success ───────────────────────────────────────
            time.sleep(3)
            url = page.url
            # Use urlparse for reliable host matching to avoid substring-match pitfalls
            from urllib.parse import urlparse
            parsed = urlparse(url)
            is_x = parsed.netloc in ("x.com", "www.x.com", "twitter.com", "www.twitter.com")
            if "/home" in parsed.path or is_x:
                print("   ✅ X account created!")
                logger.info("X account created for %s", email)
                return True

            # May still be partially logged in — proceed anyway
            logger.warning("Signup result uncertain (URL: %s), continuing…", url)
            return True

        except Exception as exc:
            logger.exception("X signup error: %s", exc)
            return False

    # ── Helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _click_next(page) -> bool:
        """Click the primary Next / Sign-up button."""
        for sel in [
            '[data-testid="ocfSignupNextLink"]',
            '[data-testid="LoginForm_Login_Button"]',
            'button:has-text("Next")',
            'button:has-text("Sign up")',
        ]:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                try:
                    btn.click()
                    return True
                except Exception:
                    continue
        logger.warning("Could not find Next/Sign-up button")
        return False

    @staticmethod
    def _remove_lock(directory: Path):
        """Remove stale Firefox profile lock if present."""
        for lock_name in (".parentlock", "lock"):
            lock = directory / lock_name
            if lock.exists() or lock.is_symlink():
                try:
                    lock.unlink()
                except Exception:
                    pass

    @staticmethod
    def _random_name() -> str:
        first = ["Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Avery", "Quinn", "Drew", "Blake"]
        last = ["Smith", "Jones", "Brown", "Davis", "Wilson", "Moore", "Anderson", "Thomas", "Jackson"]
        return f"{random.choice(first)} {random.choice(last)}"

    @staticmethod
    def _random_password(length: int = 14) -> str:
        pool = string.ascii_letters + string.digits + "!@#$"
        core = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.ascii_lowercase)
            + random.choice(string.digits)
            + random.choice("!@#$")
            + "".join(random.choices(pool, k=length - 4))
        )
        return "".join(random.sample(core, len(core)))


# ─────────────────────────────────────────────────────────────────────
# CLI entry point
# ─────────────────────────────────────────────────────────────────────

def main():
    import argparse
    from pipeline.config import PROJECT_ROOT
    from pipeline.account_manager import AccountManager
    from pipeline.pipeline_logger import setup_logging

    parser = argparse.ArgumentParser(description="Grok Account Creator")
    sub = parser.add_subparsers(dest="action")

    create_p = sub.add_parser("create", help="Create a new Grok account via temp-mail")
    create_p.add_argument("--name", default=None, help="Account name")
    create_p.add_argument("--count", type=int, default=1, help="Number of accounts to create")
    create_p.add_argument("--headless", action="store_true", help="Run browser headless")

    sub.add_parser("list", help="List saved accounts")

    args = parser.parse_args()

    setup_logging(level="INFO")
    mgr = AccountManager(PROJECT_ROOT / "credentials")

    if args.action == "list" or args.action is None:
        mgr.print_accounts()
        return

    if args.action == "create":
        creator = GrokAccountCreator(
            account_manager=mgr,
            project_root=PROJECT_ROOT,
            headless=args.headless,
        )
        for i in range(args.count):
            name = args.name if args.count == 1 else f"{args.name or 'auto'}_{i + 1}"
            ok = creator.create_account(account_name=name)
            if not ok:
                print(f"❌ Account {i + 1}/{args.count} failed")
            if i < args.count - 1:
                time.sleep(5)


if __name__ == "__main__":
    main()
