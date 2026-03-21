"""
g4f_video_generator.py — Generate video clips via g4f (GPT4Free) library.

Uses g4f.Provider.Video to generate videos through various free AI models
(Sora, Search-based video generation). Videos are returned as URLs and
downloaded to local storage.
"""

import os
import time
import logging
import requests
from pathlib import Path
from typing import Optional, List
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Import g4f conditionally
HAS_G4F = False
try:
    from g4f.client import Client
    import g4f.Provider
    HAS_G4F = True
except ImportError:
    pass


@dataclass
class GenerationResult:
    """Result from a single video clip generation."""
    success: bool
    video_path: str = ""
    error: str = ""
    duration: float = 0.0
    generation_time: float = 0
    prompt_used: str = ""
    summary: str = ""
    rate_limited: bool = False


class G4fVideoGenerator:
    """Generate video clips using g4f's free video generation providers."""

    def __init__(
        self,
        model: str = "",
        provider: str = "Video",
        output_dir: str = "",
        timeout: int = 300,
        max_retries: int = 3,
        download_timeout: int = 120,
        # Interface compatibility params (unused)
        profile_name: str = "",
        headless: bool = True,
        grok_url: str = "",
        cdp_host: str = "",
        cdp_port: int = 0,
        docker_chrome: bool = False,
        download_dir: str = "",
    ):
        if not HAS_G4F:
            raise ImportError("g4f package not installed. Run: pip install g4f")

        self.timeout = timeout
        self.max_retries = max_retries
        self.download_timeout = download_timeout
        self._model = model
        self._provider_name = provider

        from pipeline.config import PROJECT_ROOT
        # Use download_dir if provided, otherwise output_dir, otherwise default
        dir_path = download_dir or output_dir
        self.output_dir = Path(dir_path) if dir_path else PROJECT_ROOT / "data" / "temp_clips"
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Initialize g4f client
        provider_class = getattr(g4f.Provider, provider, g4f.Provider.Video)
        self._client = Client(provider=provider_class)

        # Get available models
        try:
            self._video_models = self._client.models.get_video()
        except Exception as e:
            logger.warning("Could not fetch video models: %s - will use default", e)
            self._video_models = ["sora", "search"]

        if not self._video_models:
            logger.warning("No video models returned, using defaults")
            self._video_models = ["sora", "search"]

        # Select model
        if model and model in self._video_models:
            self._model = model
        else:
            self._model = self._video_models[0]
            if model:
                logger.warning("Model '%s' not available, using '%s'", model, self._model)

        logger.info(
            "G4fVideoGenerator initialized: model=%s, available=%s",
            self._model, self._video_models
        )

    def start_browser(self):
        """No-op for interface compatibility."""
        logger.debug("g4f backend: start_browser() no-op")

    def stop_browser(self):
        """No-op for interface compatibility."""
        logger.debug("g4f backend: stop_browser() no-op")

    def authenticate(self) -> bool:
        """No-op - g4f doesn't require authentication."""
        logger.info("g4f backend does not require authentication")
        return True

    def apply_account_cookies(self, cookies: dict) -> bool:
        """No-op for interface compatibility."""
        return True

    def is_ready(self) -> bool:
        """Check if the client is properly configured."""
        return HAS_G4F and self._client is not None

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        reference_frame: Optional[str | Path] = None,
        reference_frames: Optional[List[str | Path]] = None,
        clip_duration: float = 7.0,
    ) -> GenerationResult:
        """Generate a video clip using g4f's video generation API."""
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # Warn about unsupported reference frames
        if reference_frames or reference_frame:
            logger.warning(
                "g4f backend does not support reference frames - generating from prompt only"
            )

        logger.info("g4f generating clip: %s (model=%s)", output_path.name, self._model)
        start_time = time.time()

        for attempt in range(1, self.max_retries + 1):
            try:
                result = self._generate_with_retry(prompt_text, output_path, attempt)
                if result.success:
                    result.generation_time = time.time() - start_time
                    return result

                if result.rate_limited:
                    wait = 30 * attempt
                    logger.warning(
                        "Rate limited (attempt %d/%d) - waiting %ds...",
                        attempt, self.max_retries, wait
                    )
                    time.sleep(wait)
                    continue

                if attempt < self.max_retries:
                    logger.warning(
                        "Generation failed (attempt %d/%d): %s - retrying in 10s...",
                        attempt, self.max_retries, result.error
                    )
                    time.sleep(10)
                else:
                    return result

            except Exception as e:
                logger.error("g4f error (attempt %d/%d): %s", attempt, self.max_retries, e)
                if attempt == self.max_retries:
                    return GenerationResult(
                        success=False,
                        error=f"All {self.max_retries} attempts failed: {e}",
                        prompt_used=prompt_text[:500],
                        generation_time=time.time() - start_time,
                    )
                time.sleep(10)

        return GenerationResult(
            success=False,
            error="Max retries exhausted",
            prompt_used=prompt_text[:500],
            generation_time=time.time() - start_time,
        )

    def _generate_with_retry(
        self,
        prompt_text: str,
        output_path: Path,
        attempt: int,
    ) -> GenerationResult:
        """Execute a single generation attempt."""
        logger.info("   Submitting to g4f API (attempt %d)...", attempt)

        try:
            result = self._client.media.generate(
                model=self._model,
                prompt=prompt_text,
                response_format="url",
            )
        except Exception as e:
            error_str = str(e).lower()
            rate_limited = "rate" in error_str or "quota" in error_str or "limit" in error_str
            return GenerationResult(
                success=False,
                error=str(e),
                prompt_used=prompt_text[:500],
                rate_limited=rate_limited,
            )

        # Extract URL from response
        if not result or not result.data or not result.data[0].url:
            return GenerationResult(
                success=False,
                error="No video URL in response",
                prompt_used=prompt_text[:500],
            )

        video_url = result.data[0].url
        logger.info("   Video URL received: %s", video_url[:100] if len(video_url) > 100 else video_url)

        # Download video
        try:
            self._download_video(video_url, output_path)
            logger.info("   Video saved: %s", output_path)

            return GenerationResult(
                success=True,
                video_path=str(output_path),
                prompt_used=prompt_text[:500],
                summary=f"g4f clip: {prompt_text[:80]}",
            )
        except Exception as e:
            return GenerationResult(
                success=False,
                error=f"Failed to download video: {e}",
                prompt_used=prompt_text[:500],
            )

    def _download_video(self, url: str, output_path: Path):
        """Download video from URL to local file."""
        logger.info("   Downloading video from URL...")

        response = requests.get(
            url,
            stream=True,
            timeout=self.download_timeout,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        response.raise_for_status()

        total_size = int(response.headers.get("content-length", 0))
        downloaded = 0

        with open(output_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=8192):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total_size and downloaded % (1024 * 1024) < 8192:
                        logger.info(
                            "   Downloaded %.1f / %.1f MB",
                            downloaded / 1024 / 1024,
                            total_size / 1024 / 1024
                        )

        # Verify file was created
        if not output_path.exists() or output_path.stat().st_size == 0:
            raise RuntimeError("Downloaded file is empty or missing")
