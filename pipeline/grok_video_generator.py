"""
grok_video_generator.py — Generate video clips via Grok /imagine using Botasaurus.

Uses a persistent Chrome profile (no manual cookie injection) so auth
survives across runs.  Mirrors the BotasaurusVideoGenerator interface so
main.py can swap between Arena and Grok via config.json "video_generator".

Usage:
    generator = GrokVideoGenerator(...)
    generator.ensure_authenticated()   # opens browser for login if needed
    result = generator.generate_clip(prompt_text, output_path)
"""

import logging
import subprocess
import time
from pathlib import Path
from typing import Optional

from pipeline.botasaurus_video_generator import GenerationResult

logger = logging.getLogger(__name__)


class GrokVideoGenerator:
    """Generate video clips via Grok /imagine with Botasaurus profile auth."""

    def __init__(
        self,
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        trim_seconds: float = 0,
        cookie_ttl: int = 604800,  # kept for compat, not used
    ):
        self.timeout = timeout
        self.max_retries = max_retries
        self.trim_seconds = trim_seconds

        from pipeline.config import PROJECT_ROOT
        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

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
        """Open browser for manual Grok login.

        The Chrome profile persists all cookies and session data automatically.
        Returns True if login was detected.
        """
        from pipeline.grok_adapter import botasaurus_grok_login
        logger.info("Starting Grok manual login flow...")
        return botasaurus_grok_login()

    def has_valid_auth(self) -> bool:
        """Check if the persistent Grok profile directory exists."""
        from pipeline.grok_adapter import profile_exists
        return profile_exists()

    def ensure_authenticated(self) -> bool:
        """Ensure a login session exists, triggering manual login if needed."""
        if self.has_valid_auth():
            logger.info("Grok profile exists — session should be active")
            return True
        logger.info("No Grok profile — starting manual login...")
        return self.authenticate()

    # ── Video trimming ───────────────────────────────────────────────

    def _trim_video(self, video_path: Path, trim_start: float) -> Path:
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
        output_path = Path(output_path) if output_path else self.download_dir / "clip.mp4"
        start_time = time.time()

        from pipeline.grok_adapter import botasaurus_grok_generate_video

        for attempt in range(1, self.max_retries + 1):
            logger.info("Grok generate attempt %d/%d for %s",
                        attempt, self.max_retries, output_path.name)

            result = botasaurus_grok_generate_video(
                prompt=prompt_text,
                output_dir=str(output_path.parent),
            )

            if not isinstance(result, dict):
                logger.warning("Attempt %d returned non-dict: %s", attempt, result)
                continue

            if result.get("status") == "success":
                video_path = result.get("video_path", "")
                if video_path and Path(video_path).exists() and Path(video_path) != output_path:
                    try:
                        Path(video_path).rename(output_path)
                        video_path = str(output_path)
                    except OSError:
                        import shutil
                        shutil.move(video_path, str(output_path))
                        video_path = str(output_path)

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

            # Auth expired — open login browser and retry
            if "auth_expired" in reason:
                logger.info("Session expired — triggering manual re-login...")
                if self.authenticate():
                    continue
                else:
                    return GenerationResult(
                        success=False,
                        error="Grok authentication failed",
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
