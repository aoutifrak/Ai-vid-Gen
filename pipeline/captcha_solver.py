"""
captcha_solver.py — Free captcha solving for Playwright automation.

Supports three solving strategies (tried in order):
  1. capsolver.com API  — fast, reliable; requires a free API key set via
                          CAPSOLVER_API_KEY env var or config.
  2. Audio challenge    — truly free; downloads the audio challenge and
                          transcribes it with SpeechRecognition (requires
                          `speechrecognition` and `pydub`/`ffmpeg`).
  3. CamoufFox passive  — for Cloudflare Turnstile, CamoufFox's built-in
                          stealth usually passes automatically; this strategy
                          just waits for the challenge to clear.

Usage:
    from pipeline.captcha_solver import FreeCaptchaSolver
    solver = FreeCaptchaSolver(api_key="<capsolver key or empty>")
    solved = solver.solve(page)   # auto-detects challenge type
"""

import io
import os
import time
import logging
import tempfile
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _audio_to_text(audio_url: str, page) -> Optional[str]:
    """
    Download an audio challenge from *audio_url* and transcribe it.

    Requires the `SpeechRecognition` package and either `pydub` + `ffmpeg`
    or the audio already in WAV/FLAC format.

    Returns the transcribed text in lower-case, or None on failure.
    """
    try:
        import speech_recognition as sr
    except ImportError:
        logger.warning("SpeechRecognition not installed — cannot solve audio captcha")
        return None

    mp3_path: Optional[str] = None
    wav_path: Optional[str] = None
    try:
        # Fetch audio via the browser (respects same-origin cookies)
        b64_result = page.evaluate("""async (url) => {
            try {
                const r = await fetch(url);
                if (!r.ok) return {error: 'HTTP ' + r.status};
                const buf = await r.arrayBuffer();
                const bytes = new Uint8Array(buf);
                const chunks = [];
                for (let i = 0; i < bytes.length; i += 8192)
                    chunks.push(String.fromCharCode.apply(null, bytes.subarray(i, i + 8192)));
                return {b64: btoa(chunks.join(''))};
            } catch(e) { return {error: e.message}; }
        }""", audio_url)

        if not b64_result or "b64" not in b64_result:
            logger.warning("Could not fetch audio: %s", b64_result)
            return None

        import base64
        audio_bytes = base64.b64decode(b64_result["b64"])

        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
            f.write(audio_bytes)
            mp3_path = f.name

        wav_path = mp3_path.replace(".mp3", ".wav")
        try:
            # Try pydub first
            from pydub import AudioSegment
            AudioSegment.from_mp3(mp3_path).export(wav_path, format="wav")
        except Exception:
            # Fall back to ffmpeg subprocess
            import subprocess
            result = subprocess.run(
                ["ffmpeg", "-y", "-i", mp3_path, wav_path],
                capture_output=True, timeout=30
            )
            if result.returncode != 0:
                logger.warning("ffmpeg audio conversion failed: %s", result.stderr.decode(errors="replace"))
                return None

        recognizer = sr.Recognizer()
        with sr.AudioFile(wav_path) as source:
            audio_data = recognizer.record(source)
        text = recognizer.recognize_google(audio_data).lower().strip()
        logger.info("Audio captcha transcribed: '%s'", text)
        return text

    except Exception as e:
        logger.warning("Audio transcription failed: %s", e)
        return None
    finally:
        for path in [mp3_path, wav_path]:
            try:
                if path and Path(path).exists():
                    Path(path).unlink()
            except Exception:
                pass


# ── Main solver class ─────────────────────────────────────────────────────────

class FreeCaptchaSolver:
    """
    Free captcha solver that integrates with Playwright pages.

    Strategies tried in order:
        1. capsolver.com API (if api_key is provided / CAPSOLVER_API_KEY env var set)
        2. Audio challenge solver (hCaptcha / reCAPTCHA)
        3. Passive wait for Cloudflare Turnstile to auto-clear via CamoufFox
    """

    CAPSOLVER_CREATE = "https://api.capsolver.com/createTask"
    CAPSOLVER_RESULT = "https://api.capsolver.com/getTaskResult"

    def __init__(self, api_key: str = "", timeout: int = 120):
        self.api_key = api_key or os.environ.get("CAPSOLVER_API_KEY", "")
        self.timeout = timeout

    # ── Public API ────────────────────────────────────────────────────────────

    def solve(self, page) -> bool:
        """
        Auto-detect and solve whatever captcha is present on *page*.

        Returns True if the captcha was solved (or was not present).
        """
        challenge_type = self._detect(page)
        if challenge_type is None:
            return True  # no captcha

        logger.info("Captcha detected: %s", challenge_type)

        if challenge_type == "cloudflare":
            return self._solve_cloudflare(page)
        if challenge_type == "hcaptcha":
            return self._solve_hcaptcha(page)
        if challenge_type == "recaptcha":
            return self._solve_recaptcha(page)

        logger.warning("Unknown captcha type '%s', waiting passively", challenge_type)
        return self._wait_for_clear(page)

    # ── Detection ─────────────────────────────────────────────────────────────

    def _detect(self, page) -> Optional[str]:
        """Return the captcha type string or None if no captcha is visible."""
        try:
            body = (page.inner_text("body") or "").lower()
        except Exception:
            return None

        if "cloudflare" in body or "just a moment" in body or "challenge" in body:
            return "cloudflare"

        try:
            if page.query_selector('iframe[src*="hcaptcha.com"]'):
                return "hcaptcha"
            if page.query_selector('iframe[src*="recaptcha"]'):
                return "recaptcha"
            if page.query_selector('.h-captcha, [data-hcaptcha-widget-id]'):
                return "hcaptcha"
            if page.query_selector('.g-recaptcha, [data-sitekey]'):
                return "recaptcha"
        except Exception:
            pass

        return None

    # ── Strategy 1: capsolver API ─────────────────────────────────────────────

    def _capsolver_solve_hcaptcha(self, page, site_key: str, site_url: str) -> Optional[str]:
        """Submit an hCaptcha task to capsolver and return the token."""
        if not self.api_key:
            return None
        try:
            import requests
            payload = {
                "clientKey": self.api_key,
                "task": {
                    "type": "HCaptchaTaskProxyless",
                    "websiteURL": site_url,
                    "websiteKey": site_key,
                },
            }
            resp = requests.post(self.CAPSOLVER_CREATE, json=payload, timeout=30)
            data = resp.json()
            task_id = data.get("taskId")
            if not task_id:
                logger.warning("capsolver did not return a taskId: %s", data)
                return None

            for _ in range(self.timeout // 5):
                time.sleep(5)
                r = requests.post(self.CAPSOLVER_RESULT,
                                  json={"clientKey": self.api_key, "taskId": task_id},
                                  timeout=30)
                result = r.json()
                status = result.get("status")
                if status == "ready":
                    token = result.get("solution", {}).get("gRecaptchaResponse")
                    logger.info("capsolver returned hCaptcha token")
                    return token
                if status not in ("processing", "idle"):
                    logger.warning("capsolver error: %s", result)
                    return None
        except Exception as e:
            logger.warning("capsolver API call failed: %s", e)
        return None

    def _capsolver_solve_recaptcha(self, page, site_key: str, site_url: str) -> Optional[str]:
        """Submit a reCAPTCHA v2 task to capsolver and return the token."""
        if not self.api_key:
            return None
        try:
            import requests
            payload = {
                "clientKey": self.api_key,
                "task": {
                    "type": "ReCaptchaV2TaskProxyless",
                    "websiteURL": site_url,
                    "websiteKey": site_key,
                },
            }
            resp = requests.post(self.CAPSOLVER_CREATE, json=payload, timeout=30)
            data = resp.json()
            task_id = data.get("taskId")
            if not task_id:
                return None
            for _ in range(self.timeout // 5):
                time.sleep(5)
                r = requests.post(self.CAPSOLVER_RESULT,
                                  json={"clientKey": self.api_key, "taskId": task_id},
                                  timeout=30)
                result = r.json()
                if result.get("status") == "ready":
                    token = result.get("solution", {}).get("gRecaptchaResponse")
                    return token
        except Exception as e:
            logger.warning("capsolver reCAPTCHA failed: %s", e)
        return None

    # ── Strategy 2: audio challenge ───────────────────────────────────────────

    def _solve_hcaptcha_audio(self, page) -> bool:
        """Solve hCaptcha via the audio challenge (free, no API key needed)."""
        try:
            # Switch into the hCaptcha iframe
            frame = page.frame_locator('iframe[src*="hcaptcha.com"]').first
            if not frame:
                return False

            # Click the checkbox to start the challenge
            checkbox = frame.locator('#checkbox')
            if checkbox.count() > 0:
                checkbox.click()
                time.sleep(2)

            # Check if already solved
            if self._is_hcaptcha_solved(page):
                return True

            # Click "audio challenge" button
            audio_btn = frame.locator('button[id="audio-challenge"], .challenge-audio')
            if audio_btn.count() == 0:
                # Try finding it inside the challenge frame
                challenge_frame = page.frame_locator('iframe[src*="hcaptcha.com/challenge"]').first
                audio_btn = challenge_frame.locator('button:has-text("Audio")')

            if audio_btn.count() > 0:
                audio_btn.first.click()
                time.sleep(1)

            # Get the audio source URL
            audio_src = None
            for iframe_sel in ['iframe[src*="hcaptcha.com"]', 'iframe[src*="hcaptcha.com/challenge"]']:
                try:
                    f = page.frame_locator(iframe_sel).first
                    el = f.locator('audio, source[src*=".mp3"]').first
                    if el.count() > 0:
                        audio_src = el.evaluate("el => el.src || el.currentSrc")
                        if audio_src:
                            break
                except Exception:
                    continue

            if not audio_src:
                logger.warning("Could not find hCaptcha audio source")
                return False

            text = _audio_to_text(audio_src, page)
            if not text:
                return False

            # Enter the transcribed text
            for iframe_sel in ['iframe[src*="hcaptcha.com"]', 'iframe[src*="hcaptcha.com/challenge"]']:
                try:
                    f = page.frame_locator(iframe_sel).first
                    inp = f.locator('input[id="audio-response"], input[type="text"]').first
                    if inp.count() > 0:
                        inp.fill(text)
                        time.sleep(0.5)
                        verify_btn = f.locator('button[id="verify-btn"], button:has-text("Verify")')
                        if verify_btn.count() > 0:
                            verify_btn.first.click()
                            time.sleep(2)
                            return self._is_hcaptcha_solved(page)
                except Exception:
                    continue
        except Exception as e:
            logger.warning("hCaptcha audio solve failed: %s", e)
        return False

    def _is_hcaptcha_solved(self, page) -> bool:
        try:
            token = page.evaluate("() => document.querySelector('[name=h-captcha-response]')?.value || ''")
            return bool(token and len(token) > 10)
        except Exception:
            return False

    def _solve_recaptcha_audio(self, page) -> bool:
        """Solve reCAPTCHA v2 via the audio challenge (free, no API key needed)."""
        try:
            # Find reCAPTCHA iframe
            frame = page.frame_locator('iframe[src*="recaptcha"][title*="reCAPTCHA"]').first
            checkbox = frame.locator('#recaptcha-anchor')
            if checkbox.count() > 0:
                checkbox.click()
                time.sleep(2)

            # Check if already passed
            if self._is_recaptcha_solved(page):
                return True

            # Switch to challenge frame
            challenge_frame = page.frame_locator('iframe[src*="recaptcha"][title*="challenge"]').first
            audio_btn = challenge_frame.locator('#recaptcha-audio-button')
            if audio_btn.count() > 0:
                audio_btn.click()
                time.sleep(1)

            audio_src = challenge_frame.locator('#audio-source').evaluate("el => el.src")
            if not audio_src:
                return False

            text = _audio_to_text(audio_src, page)
            if not text:
                return False

            challenge_frame.locator('#audio-response').fill(text)
            time.sleep(0.5)
            challenge_frame.locator('#recaptcha-verify-button').click()
            time.sleep(2)
            return self._is_recaptcha_solved(page)

        except Exception as e:
            logger.warning("reCAPTCHA audio solve failed: %s", e)
        return False

    def _is_recaptcha_solved(self, page) -> bool:
        try:
            token = page.evaluate("() => document.getElementById('g-recaptcha-response')?.value || ''")
            return bool(token and len(token) > 10)
        except Exception:
            return False

    # ── Strategy 3: Cloudflare passive wait ───────────────────────────────────

    def _solve_cloudflare(self, page, timeout: int = 60) -> bool:
        """
        Wait for Cloudflare Turnstile to auto-clear.

        CamoufFox's stealth features typically handle this without user
        interaction.  We just poll until the challenge page is gone.
        """
        logger.info("Waiting for Cloudflare to clear (up to %ds)...", timeout)
        for _ in range(timeout):
            time.sleep(1)
            try:
                body = (page.inner_text("body") or "").lower()
                if "just a moment" not in body and "challenge" not in body:
                    logger.info("Cloudflare cleared")
                    return True
            except Exception:
                pass
        logger.warning("Cloudflare did not clear in %ds", timeout)
        return False

    def _wait_for_clear(self, page, timeout: int = 30) -> bool:
        for _ in range(timeout):
            time.sleep(1)
            if self._detect(page) is None:
                return True
        return False

    # ── Composite solvers ─────────────────────────────────────────────────────

    def _solve_hcaptcha(self, page) -> bool:
        # Strategy 1: capsolver API
        if self.api_key:
            try:
                site_key = page.evaluate(
                    "() => document.querySelector('[data-sitekey]')?.dataset.sitekey || "
                    "document.querySelector('[data-hcaptcha-sitekey]')?.dataset.hcaptchaSitekey || ''"
                )
                site_url = page.url
                token = self._capsolver_solve_hcaptcha(page, site_key, site_url)
                if token:
                    page.evaluate(
                        """(token) => {
                            const el = document.querySelector('[name=h-captcha-response]');
                            if (el) el.value = token;
                            if (window.hcaptcha) window.hcaptcha.execute();
                        }""",
                        token,
                    )
                    logger.info("hCaptcha solved via capsolver")
                    return True
            except Exception as e:
                logger.warning("capsolver hCaptcha failed: %s", e)

        # Strategy 2: audio challenge (free)
        logger.info("Trying hCaptcha audio challenge...")
        return self._solve_hcaptcha_audio(page)

    def _solve_recaptcha(self, page) -> bool:
        # Strategy 1: capsolver API
        if self.api_key:
            try:
                site_key = page.evaluate(
                    "() => document.querySelector('.g-recaptcha, [data-sitekey]')?.dataset.sitekey || ''"
                )
                site_url = page.url
                token = self._capsolver_solve_recaptcha(page, site_key, site_url)
                if token:
                    page.evaluate(
                        """(token) => {
                            const el = document.getElementById('g-recaptcha-response');
                            if (el) el.value = token;
                        }""",
                        token,
                    )
                    logger.info("reCAPTCHA solved via capsolver")
                    return True
            except Exception as e:
                logger.warning("capsolver reCAPTCHA failed: %s", e)

        # Strategy 2: audio challenge (free)
        logger.info("Trying reCAPTCHA audio challenge...")
        return self._solve_recaptcha_audio(page)
