"""
grok_video_generator.py — Generate video clips via Grok /imagine using Botasaurus.

Mirrors the BotasaurusVideoGenerator interface so main.py can swap
between Arena and Grok generators via the config.json "video_generator" key.

Usage in main.py:
    generator = GrokVideoGenerator(...)
    generator.authenticate()          # opens browser for manual login
    result = generator.generate_clip(prompt_text, output_path)
"""

import logging
import subprocess
import time
from pathlib import Path
from typing import Optional

from pipeline.botasaurus_video_generator import GenerationResult
from pipeline.grok_cookie_manager import GrokCookieManager

logger = logging.getLogger(__name__)


class GrokVideoGenerator:
    """Generate video clips via Grok /imagine using Botasaurus browser automation.

    Same interface as BotasaurusVideoGenerator so the pipeline can swap
    generators without changes to the orchestration logic.
    """

    def __init__(
        self,
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        trim_seconds: float = 0,
        cookie_ttl: int = 604800,
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self.trim_seconds = trim_seconds

        from pipeline.config import PROJECT_ROOT
        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        self._cookie_mgr = GrokCookieManager(
            credentials_dir=PROJECT_ROOT / "credentials",
            cookie_ttl=cookie_ttl,
        )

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

    def authenticate(self) -> bool:
        """Open browser for manual Grok login and save cookies.

        Returns True if cookies were captured successfully.
        """
        from pipeline.grok_adapter import botasaurus_grok_login

        logger.info("Starting Grok manual login flow...")
        cookies = botasaurus_grok_login()

        if cookies:
            self._cookie_mgr.save_cookies(cookies)
            logger.info("Grok authentication successful — %d cookies saved", len(cookies))
            return True

        logger.error("Grok authentication failed — no cookies captured")
        return False

    def has_valid_auth(self) -> bool:
        """Check if we have valid (non-expired) Grok cookies."""
        return self._cookie_mgr.has_valid_cookies()

    def ensure_authenticated(self) -> bool:
        """Ensure valid cookies exist, triggering manual login if needed."""
        if self.has_valid_auth():
            age = self._cookie_mgr.cookie_age_seconds()
            logger.info("Using existing Grok cookies (age: %ds)", age or 0)
            return True
        logger.info("No valid Grok cookies — starting manual login...")
        return self.authenticate()

    # ── Video trimming ───────────────────────────────────────────────

    def _trim_video(self, video_path: Path, trim_start: float) -> Path:
        """Trim seconds from the start of a video.

        Uses ffmpeg to re-mux (no re-encode) starting from trim_start seconds.
        """
        trimmed = video_path.with_suffix(".trimmed.mp4")
        cmd = [
            "ffmpeg", "-y", "-ss", str(trim_start),
            "-i", str(video_path),
            "-c", "copy", "-avoid_negative_ts", "make_zero",
            str(trimmed),
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if r.returncode == 0 and trimmed.exists() and trimmed.stat().st_size > 10_000:
                trimmed.replace(video_path)
                logger.info("Trimmed %.1fs from start of %s", trim_start, video_path.name)
                return video_path
            else:
                logger.warning("Trim failed (rc=%d), keeping original", r.returncode)
                if trimmed.exists():
                    trimmed.unlink()
                return video_path
        except Exception as e:
            logger.warning("Trim error: %s — keeping original", e)
            if trimmed.exists():
                trimmed.unlink()
            return video_path

    # ── Clip generation ──────────────────────────────────────────────

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path = "",
        reference_frames: Optional[list[str | Path]] = None,
        clip_duration: float = 8.0,
    ) -> GenerationResult:
        """Generate a video clip via Grok /imagine.

        Args:
            prompt_text: The prompt for video generation.
            output_path: Where to save the resulting clip.
            reference_frames: Optional reference frames (not used by Grok currently).
            clip_duration: Desired clip duration in seconds.

        Returns:
            GenerationResult with success/failure info.
        """
        output_path = Path(output_path) if output_path else self.download_dir / "clip.mp4"
        start_time = time.time()

        # Ensure we have valid cookies
        cookies = self._cookie_mgr.load_cookies()
        if not cookies:
            return GenerationResult(
                success=False,
                error="No Grok cookies — run with --auth-grok first",
                generation_time=time.time() - start_time,
                prompt_used=prompt_text,
            )

        from pipeline.grok_adapter import botasaurus_grok_generate_video

        for attempt in range(1, self.max_retries + 1):
            logger.info(
                "Grok generate attempt %d/%d for %s",
                attempt, self.max_retries, output_path.name,
            )

            result = botasaurus_grok_generate_video(
                cookies=cookies,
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

                # Trim intro if configured
                final_path = Path(video_path) if video_path else output_path
                if self.trim_seconds > 0 and final_path.exists():
                    final_path = self._trim_video(final_path, self.trim_seconds)
                    video_path = str(final_path)

                return GenerationResult(
                    success=True,
                    video_path=video_path or str(output_path),
                    grok_url=result.get("video_url", ""),
                    generation_time=time.time() - start_time,
                    prompt_used=prompt_text,
                    summary="Generated via Grok /imagine",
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

            # Auth expired — try re-authenticating once
            if "auth_expired" in reason:
                logger.info("Grok cookies expired — triggering manual re-login...")
                if self.authenticate():
                    cookies = self._cookie_mgr.load_cookies()
                    continue  # Retry with fresh cookies
                else:
                    return GenerationResult(
                        success=False,
                        error="Grok authentication failed after cookie expiry",
                        generation_time=time.time() - start_time,
                        prompt_used=prompt_text,
                    )

            if attempt < self.max_retries:
                time.sleep(5)

        return GenerationResult(
            success=False,
            error=f"All {self.max_retries} attempts failed",
            generation_time=time.time() - start_time,
            prompt_used=prompt_text,
        )
