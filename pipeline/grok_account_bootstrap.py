"""
grok_account_bootstrap.py - Automatic Grok account provisioning with temp mail.

This module creates temporary email inboxes, attempts Grok sign-up/verification,
and stores resulting auth cookies via AccountManager for later reuse/rotation.
"""

import logging
import random
import re
import string
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

from pipeline.account_manager import AccountManager
from pipeline.chrome_video_generator import ChromeVideoGenerator

logger = logging.getLogger(__name__)


@dataclass
class TempInbox:
    """Temporary inbox credentials for mail.tm API."""

    address: str
    password: str
    token: str


class TempMailClient:
    """Minimal mail.tm client for temporary inbox lifecycle and OTP retrieval."""

    def __init__(self, base_url: str = "https://api.mail.tm"):
        self.base_url = base_url.rstrip("/")
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json"})

    def _request(self, method: str, path: str, token: str = "", **kwargs):
        headers = kwargs.pop("headers", {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        resp = self._session.request(method, f"{self.base_url}{path}", headers=headers, timeout=30, **kwargs)
        if resp.status_code >= 400:
            raise RuntimeError(f"mail.tm {method} {path} failed ({resp.status_code}): {resp.text[:200]}")
        if not resp.text:
            return {}
        return resp.json()

    def create_inbox(self) -> TempInbox:
        """Create and authenticate a new temp inbox."""
        domains_data = self._request("GET", "/domains?page=1")
        # Handle both old format (hydra:member) and new format (direct list)
        if isinstance(domains_data, list):
            members = domains_data
        else:
            members = domains_data.get("hydra:member", [])
        if not members:
            raise RuntimeError("No temp-mail domains available")

        domain = members[0]["domain"]
        local = "grok" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        address = f"{local}@{domain}"
        password = "Tm_" + "".join(random.choices(string.ascii_letters + string.digits, k=14))

        self._request("POST", "/accounts", json={"address": address, "password": password})
        token_data = self._request("POST", "/token", json={"address": address, "password": password})
        token = token_data.get("token", "")
        if not token:
            raise RuntimeError("Failed to get temp-mail auth token")

        logger.info("Created temp inbox: %s", address)
        return TempInbox(address=address, password=password, token=token)

    def wait_for_code(self, inbox: TempInbox, timeout_s: int = 180, poll_s: int = 5) -> Optional[str]:
        """Poll inbox for a likely verification code (6 digits) or magic link."""
        code_re = re.compile(r"\b(\d{6})\b")
        link_re = re.compile(r"https?://[^\s<>\"]+(?:verify|confirm|auth|token)[^\s<>\"]*", re.IGNORECASE)
        deadline = time.time() + timeout_s

        while time.time() < deadline:
            data = self._request("GET", "/messages?page=1", token=inbox.token)
            # Handle both old format (hydra:member) and new format (direct list)
            if isinstance(data, list):
                messages = data
            else:
                messages = data.get("hydra:member", [])
            for msg in messages:
                msg_id = msg.get("id")
                if not msg_id:
                    continue
                full = self._request("GET", f"/messages/{msg_id}", token=inbox.token)
                text = " ".join(
                    [
                        str(full.get("subject", "")),
                        str(full.get("intro", "")),
                        str(full.get("text", "")),
                        str(full.get("html", "")),
                    ]
                )
                # Look for 6-digit code first
                match = code_re.search(text)
                if match:
                    return match.group(1)
                # Look for verification link
                link_match = link_re.search(text)
                if link_match:
                    return f"LINK:{link_match.group(0)}"
            time.sleep(poll_s)

        return None


class GrokAccountBootstrapper:
    """Create and save multiple Grok accounts backed by temp mail inboxes."""

    def __init__(self, account_manager: AccountManager, generator: ChromeVideoGenerator):
        self.account_manager = account_manager
        self.generator = generator
        self.temp_mail = TempMailClient()

    def bootstrap_accounts(self, count: int, name_prefix: str = "grok_auto") -> list[str]:
        """Provision `count` Grok accounts and store their cookies."""
        created: list[str] = []
        self.generator.start_browser()

        for _ in range(max(0, count)):
            account_name = self.account_manager.next_auto_name(name_prefix)
            logger.info("Provisioning account: %s", account_name)

            try:
                inbox = self.temp_mail.create_inbox()
            except Exception as e:
                logger.error("Temp-mail creation failed for %s: %s", account_name, e)
                continue

            signup_password = "Grok_" + "".join(random.choices(string.ascii_letters + string.digits, k=16))
            try:
                ok = self._signup_and_verify(inbox.address, signup_password, inbox)
                if not ok:
                    logger.warning("Signup flow did not complete for %s", account_name)
                    continue

                cookies = self.generator.get_auth_cookies()
                if not cookies:
                    logger.warning("No auth cookies captured for %s", account_name)
                    continue

                if self.account_manager.add_account(account_name, cookies):
                    created.append(account_name)
                    logger.info("Saved new reusable Grok account: %s", account_name)
                else:
                    logger.warning("Failed saving account cookies for %s", account_name)
            except Exception as e:
                logger.exception("Account bootstrap failed for %s: %s", account_name, e)

        return created

    def _signup_and_verify(self, email: str, password: str, inbox: TempInbox) -> bool:
        """Best-effort signup automation for Grok email flow."""
        self.generator.ensure_browser()
        page = self.generator._page
        ctx = self.generator._ctx

        ctx.clear_cookies()
        page.goto("https://grok.com", wait_until="domcontentloaded", timeout=60_000)
        time.sleep(2)

        if not self._open_signup(page):
            logger.warning("Could not open signup form for %s", email)
            return False

        if not self._fill_signup_form(page, email, password):
            logger.warning("Could not fill signup form for %s", email)
            return False

        # Try free reCAPTCHA audio solving before waiting for email OTP.
        self._solve_captcha_if_present(page)

        code = self.temp_mail.wait_for_code(inbox, timeout_s=240, poll_s=5)
        if not code:
            logger.warning("No verification code/link received for %s", email)
            return False

        logger.info("Verification code/link received for %s", email)

        if code.startswith("LINK:"):
            # Handle magic link verification
            link = code[5:]
            logger.info("Opening verification link: %s", link[:80] + "...")
            page.goto(link, wait_until="domcontentloaded", timeout=45_000)
            time.sleep(5)  # Wait longer for login to complete

            # Wait for page to stabilize after login
            logger.info("Waiting for login to complete...")
            for i in range(10):
                time.sleep(2)
                if self._is_logged_in(page):
                    logger.info("Login completed successfully after %.1fs", (i+1) * 2)
                    break
            else:
                logger.warning("Login may not have completed - continuing anyway")

            # Navigate to main page to ensure all cookies are set
            logger.info("Navigating to imagine page to capture cookies...")
            try:
                page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=45_000)
                time.sleep(3)
            except Exception as e:
                logger.warning("Could not navigate to imagine page: %s", e)

        else:
            # Handle OTP code
            logger.info("Submitting OTP code: %s", code)
            self._submit_verification_code(page, code)

        self._solve_captcha_if_present(page)
        time.sleep(4)

        # Final login check and cookie readiness
        is_logged_in = self._is_logged_in(page)
        if is_logged_in:
            logger.info("Login verified - cookies are ready to be captured")
        return is_logged_in

    @staticmethod
    def _open_signup(page) -> bool:
        selectors = [
            'button:has-text("Sign up")',
            'a:has-text("Sign up")',
            'button:has-text("Create account")',
            'a:has-text("Create account")',
            '[role="button"]:has-text("Sign up")',
        ]
        for sel in selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    time.sleep(1)
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _fill_signup_form(page, email: str, password: str) -> bool:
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
                'input[placeholder*="mail" i]',
            ],
            email,
        )
        password_ok = _fill_first(
            [
                'input[type="password"]',
                'input[name="password"]',
                'input[autocomplete="new-password"]',
            ],
            password,
        )

        if not (email_ok and password_ok):
            return False

        submit_selectors = [
            'button[type="submit"]',
            'button:has-text("Continue")',
            'button:has-text("Sign up")',
            'button:has-text("Create")',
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
    def _submit_verification_code(page, code: str):
        # OTP split inputs (1 char each)
        try:
            otp_inputs = page.query_selector_all('input[inputmode="numeric"], input[autocomplete="one-time-code"]')
            if len(otp_inputs) >= 6:
                for i, ch in enumerate(code[: len(otp_inputs)]):
                    otp_inputs[i].fill(ch)
                time.sleep(1)
                return
        except Exception:
            pass

        # Single code input
        selectors = [
            'input[name*="code" i]',
            'input[placeholder*="code" i]',
            'input[autocomplete="one-time-code"]',
            'input[type="text"]',
        ]
        for sel in selectors:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    el.fill(code)
                    time.sleep(1)
                    break
            except Exception:
                continue

        for sel in ['button[type="submit"]', 'button:has-text("Verify")', 'button:has-text("Continue")']:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible() and btn.is_enabled():
                    btn.click()
                    return
            except Exception:
                continue

        try:
            page.keyboard.press("Enter")
        except Exception:
            pass

    @staticmethod
    def _is_logged_in(page) -> bool:
        url = (page.url or "").lower()
        if any(k in url for k in ["/login", "/signin", "/auth/"]):
            return False

        # The /imagine editor is available only for authenticated sessions.
        try:
            page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=45_000)
            time.sleep(2)
            editable = page.query_selector('[contenteditable="true"]')
            if editable and editable.is_visible():
                return True
        except Exception:
            pass

        body = ""
        try:
            body = (page.inner_text("body") or "")[:1000].lower()
        except Exception:
            pass
        return "log in" not in body and "sign in" not in body

    def _solve_captcha_if_present(self, page, max_attempts: int = 3) -> bool:
        """Solve visible reCAPTCHA using free audio challenge transcription.

        This does not require paid captcha services. It uses the browser's
        reCAPTCHA audio challenge and SpeechRecognition's free Google API.
        """
        solved_any = False
        for _ in range(max_attempts):
            if not self._has_recaptcha(page):
                return solved_any
            solved = self._solve_recaptcha_audio(page)
            if not solved:
                return solved_any
            solved_any = True
            time.sleep(1.5)
        return solved_any

    @staticmethod
    def _has_recaptcha(page) -> bool:
        """Detect common reCAPTCHA iframes."""
        try:
            if page.query_selector('iframe[src*="recaptcha" i]'):
                return True
            if page.query_selector('iframe[title*="captcha" i]'):
                return True
        except Exception:
            return False
        return False

    def _solve_recaptcha_audio(self, page) -> bool:
        """Solve one reCAPTCHA challenge via audio download + STT."""
        try:
            anchor_frame = None
            for fr in page.frames:
                surl = (fr.url or "").lower()
                if "recaptcha" in surl and "anchor" in surl:
                    anchor_frame = fr
                    break

            if anchor_frame:
                cb = anchor_frame.query_selector('#recaptcha-anchor')
                if cb:
                    cb.click()
                    time.sleep(2)

            challenge_frame = None
            for fr in page.frames:
                surl = (fr.url or "").lower()
                if "recaptcha" in surl and "bframe" in surl:
                    challenge_frame = fr
                    break

            if not challenge_frame:
                logger.info("No reCAPTCHA challenge frame detected")
                return False

            audio_btn = challenge_frame.query_selector('#recaptcha-audio-button')
            if audio_btn:
                audio_btn.click()
                time.sleep(1.5)

            src_el = challenge_frame.query_selector('a.rc-audiochallenge-tdownload-link')
            if not src_el:
                logger.warning("reCAPTCHA audio link not found")
                return False

            audio_url = src_el.get_attribute('href') or ''
            if not audio_url:
                logger.warning("reCAPTCHA audio URL missing")
                return False

            transcript = self._transcribe_audio_url(audio_url)
            if not transcript:
                logger.warning("Could not transcribe reCAPTCHA audio")
                return False

            answer = challenge_frame.query_selector('#audio-response')
            if not answer:
                logger.warning("Audio response input not found")
                return False

            answer.fill(transcript)
            time.sleep(0.3)
            verify = challenge_frame.query_selector('#recaptcha-verify-button')
            if verify:
                verify.click()
            else:
                answer.press('Enter')
            time.sleep(2.0)

            # Success signal: anchor aria-checked=true or challenge gone.
            for fr in page.frames:
                surl = (fr.url or "").lower()
                if "recaptcha" in surl and "anchor" in surl:
                    anchor = fr.query_selector('#recaptcha-anchor')
                    if anchor and (anchor.get_attribute('aria-checked') or '').lower() == 'true':
                        logger.info("reCAPTCHA solved via free audio flow")
                        return True

            logger.info("reCAPTCHA audio attempt submitted")
            return True
        except Exception as e:
            logger.warning("reCAPTCHA solver error: %s", e)
            return False

    @staticmethod
    def _transcribe_audio_url(audio_url: str) -> str:
        """Download captcha audio and transcribe with SpeechRecognition."""
        try:
            import speech_recognition as sr
        except Exception:
            logger.warning("speech_recognition not installed; skipping free captcha solver")
            return ""

        try:
            with tempfile.TemporaryDirectory(prefix="captcha_audio_") as td:
                td_path = Path(td)
                mp3_path = td_path / "captcha.mp3"
                wav_path = td_path / "captcha.wav"

                resp = requests.get(audio_url, timeout=30)
                if resp.status_code >= 400:
                    logger.warning("Failed to download captcha audio (%d)", resp.status_code)
                    return ""
                mp3_path.write_bytes(resp.content)

                conv = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(mp3_path),
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        str(wav_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if conv.returncode != 0 or not wav_path.exists():
                    logger.warning("ffmpeg conversion failed for captcha audio")
                    return ""

                recognizer = sr.Recognizer()
                with sr.AudioFile(str(wav_path)) as src:
                    audio_data = recognizer.record(src)

                text = recognizer.recognize_google(audio_data)
                normalized = re.sub(r"[^a-zA-Z0-9]", "", text).strip()
                logger.info("Captcha audio transcript: %s", normalized)
                return normalized
        except Exception as e:
            logger.warning("Captcha audio transcription failed: %s", e)
            return ""
