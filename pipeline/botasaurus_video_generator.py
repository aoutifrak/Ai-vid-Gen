"""
botasaurus_video_generator.py — Browser-based Arena video generation via Botasaurus.

Handles Cloudflare, login, prompt submission, Agree dialogs, and video
polling automatically via a real browser (Botasaurus).

Usage in main.py:
    generator = BotasaurusVideoGenerator(...)
    generator.login_with_credentials(email, password)
    result = generator.generate_clip(prompt_text, output_path)
"""

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class GenerationResult:
    """Result from a single video clip generation."""
    success: bool
    video_path: str = ""
    grok_url: str = ""
    error: str = ""
    duration: float = 0.0
    generation_time: float = 0
    prompt_used: str = ""
    summary: str = ""
    rate_limited: bool = False

logger = logging.getLogger(__name__)


class BotasaurusVideoGenerator:
    """Generate video clips via Arena AI using Botasaurus browser automation.

    Implements the same interface as ArenaVideoGenerator so main.py can
    swap generators without changes to the orchestration logic.
    """

    def __init__(
        self,
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        trim_seconds: float = 8,
        proxy_url: str = "",
        recaptcha_provider: str = "auto",
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self.trim_seconds = trim_seconds
        self.proxy_url = proxy_url
        self.recaptcha_provider = recaptcha_provider

        from pipeline.config import PROJECT_ROOT
        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        # Credentials stored via login_with_credentials()
        self._email: Optional[str] = None
        self._password: Optional[str] = None
        self._cookies: list[dict] = []

    # ── Browser lifecycle (no-ops — botasaurus manages its own) ──────

    def start_browser(self):
        pass

    def stop_browser(self):
        pass

    def is_browser_alive(self) -> bool:
        return True

    def restart_browser(self):
        pass

    # ── Authentication ───────────────────────────────────────────────

    def login_with_credentials(self, email: str, password: str) -> bool:
        """Store credentials for use during generate_clip."""
        self._email = email
        self._password = password
        logger.info("Stored credentials for %s (browser login deferred to generate_clip)", email)
        return True

    def apply_account_cookies(self, cookies: list[dict]) -> bool:
        """Store cookies (not used by browser flow, but keeps interface parity)."""
        self._cookies = cookies
        return True

    # ── Clip generation ──────────────────────────────────────────────

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path = "",
        reference_frames: Optional[list[str | Path]] = None,
        clip_duration: float = 8.0,
        reference_frame: Optional[str | Path] = None,
        auth_refresh_callback=None,
    ) -> GenerationResult:
        output_path = Path(output_path) if output_path else self.download_dir / "clip.mp4"
        start_time = time.time()

        if not self._email or not self._password:
            return GenerationResult(
                success=False,
                error="No credentials — call login_with_credentials() first",
                generation_time=time.time() - start_time,
                prompt_used=prompt_text,
            )

        from pipeline.botasaurus_adapter import botasaurus_generate_video

        for attempt in range(1, self.max_retries + 1):
            logger.info(
                "Botasaurus generate attempt %d/%d for %s",
                attempt, self.max_retries, output_path.name,
            )

            result = botasaurus_generate_video(
                email=self._email,
                password=self._password,
                prompt=prompt_text,
                output_dir=str(output_path.parent),
            )

            if not isinstance(result, dict):
                logger.warning("Attempt %d returned non-dict: %s", attempt, result)
                continue

            if result.get("status") == "success":
                video_path = result.get("video_path", "")
                # Move/rename to the expected output_path if different
                if video_path and Path(video_path).exists() and Path(video_path) != output_path:
                    try:
                        Path(video_path).rename(output_path)
                        video_path = str(output_path)
                    except OSError:
                        import shutil
                        shutil.move(video_path, str(output_path))
                        video_path = str(output_path)

                return GenerationResult(
                    success=True,
                    video_path=video_path or str(output_path),
                    grok_url=result.get("video_url", ""),
                    generation_time=time.time() - start_time,
                    prompt_used=prompt_text,
                    summary="Generated via Botasaurus browser",
                )

            if result.get("rate_limited"):
                return GenerationResult(
                    success=False,
                    error="Rate limited",
                    rate_limited=True,
                    generation_time=time.time() - start_time,
                    prompt_used=prompt_text,
                )

            reason = result.get("reason") or result.get("error") or "Unknown error"
            logger.warning("Attempt %d failed: %s", attempt, reason)

            # Account not recognized by Arena — don't retry, bubble up immediately
            if "account_not_recognized" in reason:
                return GenerationResult(
                    success=False,
                    error="account_not_recognized",
                    generation_time=time.time() - start_time,
                    prompt_used=prompt_text,
                )

            # Try auth refresh on auth-related errors
            error_lower = reason.lower()
            if any(kw in error_lower for kw in ["auth", "login", "unauthorized"]):
                if auth_refresh_callback and attempt < self.max_retries:
                    logger.info("Attempting auth refresh...")
                    auth_refresh_callback()

            if attempt < self.max_retries:
                time.sleep(5)

        return GenerationResult(
            success=False,
            error=f"All {self.max_retries} attempts failed",
            generation_time=time.time() - start_time,
            prompt_used=prompt_text,
        )
