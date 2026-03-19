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
from pipeline.config import PROJECT_ROOT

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
        try:
            resp = self._session.request(method, f"{self.base_url}{path}", headers=headers, timeout=30, **kwargs)
        except requests.RequestException as e:
            raise RuntimeError(f"mail.tm request error for {path}: {e}") from e
        if resp.status_code >= 400:
            raise RuntimeError(f"mail.tm {method} {path} failed ({resp.status_code}): {resp.text[:200]}")
        if not resp.text:
            return {}
        return resp.json()

    @staticmethod
    def _extract_members(payload):
        """Support both Hydra payloads and plain JSON arrays."""
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            members = payload.get("hydra:member")
            if isinstance(members, list):
                return members
            if isinstance(payload.get("items"), list):
                return payload["items"]
            if isinstance(payload.get("data"), list):
                return payload["data"]
        return []

    def create_inbox(self) -> TempInbox:
        """Create and authenticate a new temp inbox."""
        domains_data = self._request("GET", "/domains?page=1")
        members = self._extract_members(domains_data)
        if not members:
            raise RuntimeError("No temp-mail domains available")

        first = members[0] if isinstance(members[0], dict) else {}
        domain = first.get("domain") or first.get("name")
        if not domain:
            raise RuntimeError(f"Unexpected domain payload shape: {type(members[0]).__name__}")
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
        """Poll inbox for a likely verification code (6 digits)."""
        code_re = re.compile(r"\b(\d{6})\b")
        deadline = time.time() + timeout_s
        try:
            while time.time() < deadline:
                try:
                    data = self._request("GET", "/messages?page=1", token=inbox.token)
                except Exception as e:
                    logger.warning("Temp-mail poll failed: %s", e)
                    time.sleep(poll_s)
                    continue

                messages = self._extract_members(data)
                for msg in messages:
                    if not isinstance(msg, dict):
                        continue
                    msg_id = msg.get("id")
                    if not msg_id:
                        continue
                    try:
                        full = self._request("GET", f"/messages/{msg_id}", token=inbox.token)
                    except Exception as e:
                        logger.warning("Temp-mail message fetch failed (%s): %s", msg_id, e)
                        continue
                    if not isinstance(full, dict):
                        continue
                    text = " ".join(
                        [
                            str(full.get("subject", "")),
                            str(full.get("intro", "")),
                            str(full.get("text", "")),
                            str(full.get("html", "")),
                        ]
                    )
                    match = code_re.search(text)
                    if match:
                        return match.group(1)
                time.sleep(poll_s)
        except KeyboardInterrupt:
            logger.warning("OTP polling interrupted by user")
            return None

        return None


class GrokAccountBootstrapper:
    """Create and save multiple Grok accounts backed by temp mail inboxes."""

    def __init__(self, account_manager: AccountManager, generator: ChromeVideoGenerator):
        self.account_manager = account_manager
        self.generator = generator
        self.temp_mail = TempMailClient()
        self.debug_dir = PROJECT_ROOT / "data" / "debug_bootstrap"
        self.debug_dir.mkdir(parents=True, exist_ok=True)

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
            self._save_debug_snapshot(page, "open_signup_failed")
            return False

        if not self._start_email_signup(page, email):
            logger.warning("Could not fill signup form for %s", email)
            self._save_debug_snapshot(page, "fill_signup_failed")
            return False

        if self._has_email_submission_error(page):
            logger.warning("Email submission rejected by signup page for %s", email)
            self._save_debug_snapshot(page, "email_rejected")
            return False

        # Try free reCAPTCHA audio solving before waiting for email OTP.
        self._solve_captcha_if_present(page)

        code = self.temp_mail.wait_for_code(inbox, timeout_s=240, poll_s=5)
        if not code:
            logger.warning("No verification code received for %s", email)
            return False

        logger.info("Verification code received for %s", email)
        self._submit_verification_code(page, code)
        self._solve_captcha_if_present(page)
        if not self._complete_signup_profile(page, password):
            logger.warning("Could not complete signup profile for %s", email)
            self._save_debug_snapshot(page, "complete_signup_failed")
            return False
        time.sleep(4)

        return self._is_logged_in(page)

    @staticmethod
    def _iter_targets(page):
        """Yield page then frames to support auth UIs rendered in iframes."""
        yield page
        for fr in page.frames:
            if fr != page.main_frame:
                yield fr

    def _open_signup(self, page) -> bool:
        selectors = [
            'button:has-text("Sign up with email")',
            'a:has-text("Sign up with email")',
            'button:has-text("Sign up with your email")',
            'a:has-text("Sign up with your email")',
            'button:has-text("Sign up")',
            'a:has-text("Sign up")',
            'button:has-text("Create account")',
            'a:has-text("Create account")',
            '[role="button"]:has-text("Sign up")',
            'button:has-text("Continue with email")',
            'a:has-text("Continue with email")',
            'button:has-text("Use email")',
            'button:has-text("Get started")',
        ]
        for target in self._iter_targets(page):
            for sel in selectors:
                try:
                    btn = target.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click()
                        time.sleep(1)
                        return True
                except Exception:
                    continue

        # JS text scan fallback
        try:
            clicked = page.evaluate(
                """
                () => {
                    const candidates = ['sign up with email', 'sign up with your email', 'create account', 'sign up', 'continue with email', 'use email', 'get started'];
                    const nodes = document.querySelectorAll('button, a, [role="button"]');
                    for (const n of nodes) {
                        const txt = (n.textContent || '').trim().toLowerCase();
                        if (!txt) continue;
                        if (candidates.some(c => txt.includes(c))) {
                            n.click();
                            return txt;
                        }
                    }
                    return '';
                }
                """
            )
            if clicked:
                time.sleep(1)
                return True
        except Exception:
            pass
        return False

    def _start_email_signup(self, page, email: str) -> bool:
        def _fill_first(target, selectors, value):
            for sel in selectors:
                try:
                    el = target.query_selector(sel)
                    if el and el.is_visible():
                        el.click()
                        el.fill(value)
                        return True
                except Exception:
                    continue
            return False

        def _submit(target):
            submit_selectors = [
                'button[type="submit"]',
                'button:has-text("Continue")',
                'button:has-text("Next")',
                'button:has-text("Sign up")',
                'button:has-text("Create")',
                'button:has-text("Send code")',
                'button:has-text("Email code")',
            ]
            for sel in submit_selectors:
                try:
                    btn = target.query_selector(sel)
                    if btn and btn.is_visible() and btn.is_enabled():
                        btn.click()
                        time.sleep(1.3)
                        return True
                except Exception:
                    continue
            try:
                target.keyboard.press("Enter")
                time.sleep(1.0)
                return True
            except Exception:
                return False

        mode_selectors = [
            'button:has-text("Sign up with email")',
            'a:has-text("Sign up with email")',
            'button:has-text("Sign up with your email")',
            'a:has-text("Sign up with your email")',
            'button:has-text("Use email")',
            'button:has-text("Continue with email")',
        ]

        email_selectors = [
            'input[type="email"]',
            'input[name="email"]',
            'input[name*="email" i]',
            'input[id*="email" i]',
            'input[autocomplete="email"]',
            'input[placeholder*="mail" i]',
            'input[placeholder*="email" i]',
            'input[name*="identifier" i]',
            'input[type="text"][name*="user" i]',
            'input[type="text"]',
        ]

        deadline = time.time() + 15
        while time.time() < deadline:
            # Step A: force email-signup mode if a button is present.
            clicked_mode = False
            for target in self._iter_targets(page):
                for sel in mode_selectors:
                    try:
                        btn = target.query_selector(sel)
                        if btn and btn.is_visible() and btn.is_enabled():
                            btn.click()
                            clicked_mode = True
                            time.sleep(0.6)
                    except Exception:
                        continue

            # JS fallback for sites where pseudo selectors are unreliable.
            try:
                js_clicked = page.evaluate(
                    """
                    () => {
                        const wanted = ['sign up with email', 'sign up with your email'];
                        const els = Array.from(document.querySelectorAll('button, a, [role="button"]'));
                        for (const el of els) {
                            const txt = (el.textContent || '').trim().toLowerCase();
                            if (wanted.some(w => txt.includes(w))) {
                                el.click();
                                return txt;
                            }
                        }
                        return '';
                    }
                    """
                )
                if js_clicked:
                    clicked_mode = True
                    logger.info("Activated email signup mode via JS click: %s", js_clicked)
                    time.sleep(0.6)
            except Exception:
                pass

            # Free Turnstile attempt: click visible challenge frame if present.
            self._try_turnstile_click(page)

            # Step B: once email input appears, fill and submit.
            for target in self._iter_targets(page):
                if _fill_first(target, email_selectors, email):
                    logger.info("Email field found and populated for signup")
                    _submit(target)
                    return True

            if clicked_mode:
                logger.info("Clicked email signup mode, waiting for input fields...")

            time.sleep(0.5)

        return False

    @staticmethod
    def _try_turnstile_click(page):
        """Best-effort free interaction for Cloudflare Turnstile widgets."""
        try:
            for fr in page.frames:
                surl = (fr.url or "").lower()
                if "turnstile" not in surl and "challenges.cloudflare.com" not in surl:
                    continue
                # Typical Turnstile checkbox selector.
                for sel in ['input[type="checkbox"]', '[role="checkbox"]', '.ctp-checkbox-label']:
                    try:
                        el = fr.query_selector(sel)
                        if el and el.is_visible():
                            el.click()
                            time.sleep(0.7)
                            return
                    except Exception:
                        continue
        except Exception:
            return

    def _complete_signup_profile(self, page, password: str) -> bool:
        """Fill final profile step shown after email OTP verification."""
        first_name = "Alex"
        last_name = "Grok"

        # Try for a short period because this step may render after transition.
        deadline = time.time() + 20
        while time.time() < deadline:
            for target in self._iter_targets(page):
                try:
                    fn = target.query_selector('input[name*="first" i], input[placeholder*="first" i]')
                    ln = target.query_selector('input[name*="last" i], input[placeholder*="last" i]')
                    pw = target.query_selector('input[type="password"], input[name*="password" i]')
                    if fn and fn.is_visible():
                        fn.fill(first_name)
                    if ln and ln.is_visible():
                        ln.fill(last_name)
                    if pw and pw.is_visible():
                        pw.fill(password)

                    for sel in [
                        'button:has-text("Complete sign up")',
                        'button:has-text("Complete your sign up")',
                        'button:has-text("Continue")',
                        'button[type="submit"]',
                    ]:
                        btn = target.query_selector(sel)
                        if btn and btn.is_visible() and btn.is_enabled():
                            btn.click()
                            time.sleep(1.5)
                            return True
                except Exception:
                    continue
            time.sleep(0.6)
        return False

    def _save_debug_snapshot(self, page, tag: str):
        """Save screenshot and html for selector tuning."""
        ts = time.strftime("%Y%m%d_%H%M%S")
        png = self.debug_dir / f"{tag}_{ts}.png"
        html = self.debug_dir / f"{tag}_{ts}.html"
        try:
            page.screenshot(path=str(png), full_page=True)
        except Exception:
            pass
        try:
            html.write_text(page.content(), encoding="utf-8")
        except Exception:
            pass
        logger.info("Saved debug snapshot: %s, %s", png.name, html.name)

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

    @staticmethod
    def _has_email_submission_error(page) -> bool:
        """Check page body for explicit email submission errors."""
        try:
            body = (page.inner_text("body") or "").lower()
        except Exception:
            return False
        markers = [
            "invalid email address",
            "could not send verification code",
            "too many attempts",
            "domain",
            "rejected",
            "flagged for review",
        ]
        return any(m in body for m in markers)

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
