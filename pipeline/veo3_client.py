"""
veo3_client.py — Generate video clips via Google Veo 3 API.

Uses the google-genai SDK to generate videos through the Veo 3 API.
Supports text-to-video generation with negative prompts, aspect ratio,
resolution, and duration control.

API key is loaded from .env (GOOGLE_API_KEY).
"""

import os
import time
import logging
from pathlib import Path
from typing import Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Veo3Result:
    """Result from a single Veo 3 video generation."""
    success: bool
    video_path: str = ""
    error: str = ""
    duration: float = 0.0
    generation_time: float = 0.0
    prompt_used: str = ""
    negative_prompt: str = ""
    summary: str = ""
    rate_limited: bool = False


class Veo3Client:
    """
    Generate video clips using Google's Veo 3 API.

    Uses the google-genai SDK with API key authentication.
    Supports text-to-video with negative prompts, configurable
    aspect ratio, resolution, and duration.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "veo-3.0-generate-001",
        aspect_ratio: str = "16:9",
        resolution: str = "720p",
        duration_seconds: int = 8,
        person_generation: str = "",
        output_dir: str = "",
        max_retries: int = 3,
        poll_interval: int = 10,
    ):
        self.api_key = api_key or os.getenv("GOOGLE_API_KEY", "")
        if not self.api_key:
            raise ValueError(
                "GOOGLE_API_KEY not set. Add it to .env or pass api_key parameter."
            )

        self.model = model
        self.aspect_ratio = aspect_ratio
        self.resolution = resolution
        self.duration_seconds = duration_seconds
        self.person_generation = person_generation
        self.max_retries = max_retries
        self.poll_interval = poll_interval

        self.output_dir = Path(output_dir) if output_dir else Path("data/temp_clips")
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Initialize the google genai client
        try:
            from google import genai
            self._genai = genai
            self._client = genai.Client(api_key=self.api_key)
            self._types = genai.types
            logger.info(
                "Veo3Client initialized: model=%s, resolution=%s, aspect=%s, duration=%ds",
                self.model, self.resolution, self.aspect_ratio, self.duration_seconds,
            )
        except ImportError:
            raise ImportError(
                "google-genai package not installed. Run: pip install google-genai"
            )

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        negative_prompt: str = "",
        reference_frame: Optional[str] = None,
        clip_duration: Optional[int] = None,
        aspect_ratio: Optional[str] = None,
        resolution: Optional[str] = None,
    ) -> Veo3Result:
        """
        Generate a video clip using the Veo 3 API.

        Args:
            prompt_text: The scene description / prompt for video generation.
            output_path: Where to save the generated video file.
            negative_prompt: What NOT to include in the video.
            reference_frame: Path to a reference image (used as first frame).
            clip_duration: Override duration in seconds (4, 6, or 8).
            aspect_ratio: Override aspect ratio ("16:9" or "9:16").
            resolution: Override resolution ("720p", "1080p", "4k").

        Returns:
            Veo3Result with success status and file path.
        """
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        duration = clip_duration or self.duration_seconds
        ar = aspect_ratio or self.aspect_ratio
        res = resolution or self.resolution

        logger.info(
            "🎬 Veo3 generating clip: %s (duration=%ds, resolution=%s, aspect=%s)",
            output_path.name, duration, res, ar,
        )
        if negative_prompt:
            logger.info("   Negative prompt: %s", negative_prompt[:100])

        start_time = time.time()

        for attempt in range(1, self.max_retries + 1):
            try:
                result = self._generate_with_retry(
                    prompt_text=prompt_text,
                    output_path=output_path,
                    negative_prompt=negative_prompt,
                    reference_frame=reference_frame,
                    duration=duration,
                    aspect_ratio=ar,
                    resolution=res,
                    attempt=attempt,
                )
                if result.success:
                    result.generation_time = time.time() - start_time
                    return result

                if result.rate_limited:
                    wait = 30 * attempt
                    logger.warning(
                        "⚠ Rate limited (attempt %d/%d) — waiting %ds...",
                        attempt, self.max_retries, wait,
                    )
                    time.sleep(wait)
                    continue

                # Non-retryable error
                if attempt < self.max_retries:
                    logger.warning(
                        "Generation failed (attempt %d/%d): %s — retrying in 10s...",
                        attempt, self.max_retries, result.error,
                    )
                    time.sleep(10)
                else:
                    return result

            except Exception as e:
                logger.error(
                    "Veo3 error (attempt %d/%d): %s",
                    attempt, self.max_retries, e,
                )
                if attempt == self.max_retries:
                    return Veo3Result(
                        success=False,
                        error=f"All {self.max_retries} attempts failed: {e}",
                        prompt_used=prompt_text,
                        negative_prompt=negative_prompt,
                        generation_time=time.time() - start_time,
                    )
                time.sleep(10)

        return Veo3Result(
            success=False,
            error="Max retries exhausted",
            prompt_used=prompt_text,
            negative_prompt=negative_prompt,
            generation_time=time.time() - start_time,
        )

    def _generate_with_retry(
        self,
        prompt_text: str,
        output_path: Path,
        negative_prompt: str,
        reference_frame: Optional[str],
        duration: int,
        aspect_ratio: str,
        resolution: str,
        attempt: int,
    ) -> Veo3Result:
        """Execute a single generation attempt via the Veo 3 API."""

        # Build generation config
        config_kwargs = {
            "aspect_ratio": aspect_ratio,
        }

        # Only include person_generation if explicitly configured
        if self.person_generation:
            config_kwargs["person_generation"] = self.person_generation

        # Only include resolution if not default 720p (to avoid issues)
        if resolution and resolution != "720p":
            config_kwargs["resolution"] = resolution

        # Add negative prompt if provided
        if negative_prompt and negative_prompt.strip():
            config_kwargs["negative_prompt"] = negative_prompt.strip()

        # Duration — Veo 3 supports 4, 6, 8 seconds
        if duration in (4, 6, 8):
            config_kwargs["duration_seconds"] = duration

        config = self._types.GenerateVideosConfig(**config_kwargs)

        # Build generation kwargs
        gen_kwargs = {
            "model": self.model,
            "prompt": prompt_text,
            "config": config,
        }

        # Add reference frame as starting image if provided
        if reference_frame and Path(reference_frame).exists():
            try:
                ref_path = Path(reference_frame)
                # Read image as base64 and build Image object
                import base64
                import mimetypes

                mime_type = mimetypes.guess_type(str(ref_path))[0] or "image/png"
                with open(ref_path, "rb") as f:
                    image_bytes = f.read()

                image_obj = self._types.Image(
                    image_bytes=image_bytes,
                    mime_type=mime_type,
                )
                gen_kwargs["image"] = image_obj
                logger.info("   Reference frame loaded: %s (%s)", ref_path.name, mime_type)
            except Exception as e:
                logger.warning("Failed to load reference frame: %s — generating without it", e)

        # Start video generation (async operation)
        logger.info(
            "   Submitting to Veo 3 API (attempt %d)...",
            attempt,
        )
        operation = self._client.models.generate_videos(**gen_kwargs)

        # Poll for completion
        poll_count = 0
        max_polls = 60  # ~10 minutes at 10s intervals
        while not operation.done:
            poll_count += 1
            if poll_count > max_polls:
                return Veo3Result(
                    success=False,
                    error=f"Generation timed out after {max_polls * self.poll_interval}s of polling",
                    prompt_used=prompt_text,
                    negative_prompt=negative_prompt,
                )

            if poll_count % 6 == 0:
                logger.info(
                    "   Still generating... (%ds elapsed)",
                    poll_count * self.poll_interval,
                )

            time.sleep(self.poll_interval)
            operation = self._client.operations.get(operation)

        # Check for errors in the response
        if not operation.response or not operation.response.generated_videos:
            error_msg = "No video generated"
            if hasattr(operation, 'error') and operation.error:
                error_msg = str(operation.error)
            # Check if rate limited
            rate_limited = "rate" in error_msg.lower() or "quota" in error_msg.lower()
            return Veo3Result(
                success=False,
                error=error_msg,
                prompt_used=prompt_text,
                negative_prompt=negative_prompt,
                rate_limited=rate_limited,
            )

        # Download the generated video
        generated_video = operation.response.generated_videos[0]
        try:
            self._client.files.download(file=generated_video.video)
            generated_video.video.save(str(output_path))
            logger.info("   ✅ Video saved: %s", output_path)

            return Veo3Result(
                success=True,
                video_path=str(output_path),
                prompt_used=prompt_text,
                negative_prompt=negative_prompt,
                summary=f"Veo3 clip: {prompt_text[:80]}",
            )
        except Exception as e:
            return Veo3Result(
                success=False,
                error=f"Failed to download/save video: {e}",
                prompt_used=prompt_text,
                negative_prompt=negative_prompt,
            )

    def is_ready(self) -> bool:
        """Check if the client is properly configured and ready."""
        try:
            # Simple API connectivity check
            return self._client is not None and self.api_key != ""
        except Exception:
            return False
