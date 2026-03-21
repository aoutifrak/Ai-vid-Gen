"""
grok_api_client.py — Generate video clips via Grok API using requests + cookies.

Direct API client for Grok video generation using HTTP requests instead of browser
automation. Uses cookie-based authentication from saved accounts.
"""

import os
import re
import time
import json
import logging
import requests
from pathlib import Path
from typing import Optional, List, Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Type alias for progress callback
ProgressCallback = Optional[Callable[[str, float], None]]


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


class GrokAPIClient:
    """
    Generate video clips using Grok's API with requests + cookies.

    This client uses direct HTTP requests instead of browser automation,
    making it faster and more reliable. Authentication is handled via
    cookies from saved accounts.
    """

    def __init__(
        self,
        cookies: Optional[List[dict]] = None,
        grok_url: str = "https://grok.com",
        api_base: str = "https://api.grok.com",
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        poll_interval: int = 5,
        enable_request_logging: bool = False,
    ):
        """
        Initialize the Grok API client.

        Args:
            cookies: List of cookie dicts with name, value, domain, etc.
            grok_url: Base URL for Grok web interface
            api_base: Base URL for Grok API endpoints
            timeout: Maximum time to wait for video generation (seconds)
            max_retries: Maximum number of retry attempts
            download_dir: Directory to save generated videos
            poll_interval: Seconds to wait between status checks
            enable_request_logging: Enable detailed HTTP request/response logging
        """
        self.grok_url = grok_url
        self.api_base = api_base
        self.timeout = timeout
        self.max_retries = max_retries
        self.poll_interval = poll_interval
        self.enable_request_logging = enable_request_logging

        # Setup download directory
        from pipeline.config import PROJECT_ROOT
        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        # Create requests session with cookies
        self.session = requests.Session()

        # Enable connection pooling for better performance
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=10,
            pool_maxsize=20,
            max_retries=0  # We handle retries manually
        )
        self.session.mount('http://', adapter)
        self.session.mount('https://', adapter)

        self._apply_cookies(cookies or [])

        # Set default headers
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": self.grok_url,
            "Referer": f"{self.grok_url}/imagine",
            "Content-Type": "application/json",
        })

        logger.info("GrokAPIClient initialized (api_base=%s, timeout=%ds)", self.api_base, self.timeout)

    def _apply_cookies(self, cookies: List[dict]) -> None:
        """Apply cookies to the requests session."""
        for cookie in cookies:
            self.session.cookies.set(
                name=cookie.get("name", ""),
                value=cookie.get("value", ""),
                domain=cookie.get("domain", ".grok.com"),
                path=cookie.get("path", "/"),
            )
        logger.debug("Applied %d cookies to session", len(cookies))

    def _log_request(self, method: str, url: str, **kwargs):
        """Log HTTP request details if logging is enabled."""
        if self.enable_request_logging:
            logger.info("HTTP Request: %s %s", method, url)
            if "json" in kwargs:
                logger.debug("Request payload: %s", json.dumps(kwargs["json"], indent=2)[:500])
            if "headers" in kwargs:
                logger.debug("Request headers: %s", kwargs["headers"])

    def _log_response(self, response: requests.Response):
        """Log HTTP response details if logging is enabled."""
        if self.enable_request_logging:
            logger.info("HTTP Response: %d %s", response.status_code, response.url)
            logger.debug("Response headers: %s", dict(response.headers))
            try:
                if response.headers.get("content-type", "").startswith("application/json"):
                    logger.debug("Response body: %s", response.text[:500])
            except:
                pass

    def update_cookies(self, cookies: List[dict]) -> None:
        """Update session cookies (e.g., after account rotation)."""
        self.session.cookies.clear()
        self._apply_cookies(cookies)
        logger.info("Session cookies updated")

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        reference_frames: Optional[List[str]] = None,
        clip_duration: Optional[float] = None,
        retry_count: int = 0,
        progress_callback: ProgressCallback = None,
    ) -> GenerationResult:
        """
        Generate a video clip using the Grok API.

        Args:
            prompt_text: Text prompt describing the video to generate
            output_path: Path where the generated video should be saved
            reference_frames: Optional list of reference frame paths for continuity
            clip_duration: Desired duration in seconds (if supported)
            retry_count: Current retry attempt number
            progress_callback: Optional callback function(status: str, progress: float)
                             called during generation to report progress

        Returns:
            GenerationResult with success status, video path, and metadata
        """
        start_time = time.time()
        output_path = Path(output_path)

        logger.info("Generating clip via API: prompt='%s' (len=%d chars)",
                   prompt_text[:60], len(prompt_text))

        def report_progress(status: str, progress: float):
            """Helper to report progress if callback is provided."""
            if progress_callback:
                try:
                    progress_callback(status, progress)
                except Exception as e:
                    logger.warning("Progress callback failed: %s", e)

        try:
            # Step 1: Submit generation request
            report_progress("Submitting generation request", 0.1)
            job_id = self._submit_generation(prompt_text, reference_frames, clip_duration)
            if not job_id:
                return GenerationResult(
                    success=False,
                    error="Failed to submit generation request",
                    prompt_used=prompt_text,
                )

            logger.info("Generation job submitted: job_id=%s", job_id)
            report_progress("Request submitted, waiting for completion", 0.2)

            # Step 2: Poll for completion
            video_url = self._poll_for_completion(job_id, start_time, progress_callback)
            if not video_url:
                return GenerationResult(
                    success=False,
                    error=f"Video generation timed out after {self.timeout}s",
                    prompt_used=prompt_text,
                )

            logger.info("Video ready: %s", video_url[:100])
            report_progress("Video ready, downloading", 0.9)

            # Step 3: Download video
            if not self._download_video(video_url, output_path):
                return GenerationResult(
                    success=False,
                    error="Failed to download generated video",
                    prompt_used=prompt_text,
                )

            generation_time = time.time() - start_time
            logger.info("✅ Clip generated in %.1fs: %s", generation_time, output_path.name)
            report_progress("Complete", 1.0)

            return GenerationResult(
                success=True,
                video_path=str(output_path),
                prompt_used=prompt_text,
                generation_time=generation_time,
                summary=prompt_text[:200],
            )

        except requests.exceptions.HTTPError as e:
            # Check for rate limiting
            if e.response.status_code == 429:
                logger.warning("Rate limited by Grok API (HTTP 429)")
                return GenerationResult(
                    success=False,
                    error="Rate limited",
                    prompt_used=prompt_text,
                    rate_limited=True,
                )

            error_msg = f"HTTP error {e.response.status_code}: {str(e)}"
            logger.error("Generation failed: %s", error_msg)

            # Retry on 5xx errors
            if e.response.status_code >= 500 and retry_count < self.max_retries:
                logger.info("Retrying after server error (attempt %d/%d)",
                           retry_count + 1, self.max_retries)
                time.sleep(5 * (retry_count + 1))
                return self.generate_clip(
                    prompt_text, output_path, reference_frames,
                    clip_duration, retry_count + 1
                )

            return GenerationResult(
                success=False,
                error=error_msg,
                prompt_used=prompt_text,
            )

        except Exception as e:
            error_msg = f"Unexpected error: {str(e)}"
            logger.error("Generation failed: %s", error_msg, exc_info=True)
            return GenerationResult(
                success=False,
                error=error_msg,
                prompt_used=prompt_text,
            )

    def _submit_generation(
        self,
        prompt: str,
        reference_frames: Optional[List[str]] = None,
        duration: Optional[float] = None,
    ) -> Optional[str]:
        """
        Submit a video generation request to the Grok API.

        Returns:
            Job ID if successful, None otherwise
        """
        # Build the request payload
        payload = {
            "prompt": prompt,
            "model": "grok-3",
            "mode": "video",
        }

        if duration:
            payload["duration"] = duration

        # Handle reference frames if provided
        if reference_frames:
            logger.info("Including %d reference frames", len(reference_frames))
            # For now, we'll include them as base64 encoded images
            # This might need adjustment based on actual API requirements
            payload["reference_images"] = self._encode_reference_frames(reference_frames)

        # Try multiple possible API endpoints
        endpoints = [
            f"{self.api_base}/v1/imagine/generate",
            f"{self.api_base}/v1/video/generate",
            f"{self.grok_url}/api/imagine/generate",
            f"{self.grok_url}/api/video/generate",
        ]

        for endpoint in endpoints:
            try:
                logger.debug("Trying endpoint: %s", endpoint)
                self._log_request("POST", endpoint, json=payload)

                response = self.session.post(
                    endpoint,
                    json=payload,
                    timeout=30,
                )

                self._log_response(response)

                if response.status_code == 404:
                    # Try next endpoint
                    continue

                response.raise_for_status()

                data = response.json()
                job_id = data.get("job_id") or data.get("id") or data.get("task_id")

                if job_id:
                    logger.info("Generation submitted to %s", endpoint)
                    return job_id

            except requests.exceptions.RequestException as e:
                logger.debug("Endpoint %s failed: %s", endpoint, e)
                continue

        logger.error("All API endpoints failed. Video generation may require browser automation.")
        return None

    def _encode_reference_frames(self, frame_paths: List[str]) -> List[str]:
        """Encode reference frame images as base64."""
        import base64
        encoded = []

        for path in frame_paths:
            try:
                with open(path, "rb") as f:
                    img_data = f.read()
                    b64 = base64.b64encode(img_data).decode("utf-8")
                    encoded.append(b64)
            except Exception as e:
                logger.warning("Failed to encode reference frame %s: %s", path, e)

        return encoded

    def _poll_for_completion(
        self,
        job_id: str,
        start_time: float,
        progress_callback: ProgressCallback = None,
    ) -> Optional[str]:
        """
        Poll the Grok API for job completion and return video URL.

        Args:
            job_id: The generation job ID
            start_time: When generation started (for timeout calculation)
            progress_callback: Optional callback for progress updates

        Returns:
            Video URL if completed, None if timeout or error
        """
        # Try multiple possible status endpoints
        status_endpoints = [
            f"{self.api_base}/v1/imagine/status/{job_id}",
            f"{self.api_base}/v1/video/status/{job_id}",
            f"{self.grok_url}/api/imagine/status/{job_id}",
            f"{self.grok_url}/api/video/status/{job_id}",
        ]

        # Find which endpoint works
        working_endpoint = None
        for endpoint in status_endpoints:
            try:
                response = self.session.get(endpoint, timeout=10)
                if response.status_code != 404:
                    working_endpoint = endpoint
                    break
            except:
                continue

        if not working_endpoint:
            logger.error("No working status endpoint found")
            return None

        logger.info("Polling for completion (endpoint: %s)", working_endpoint)

        poll_count = 0
        while time.time() - start_time < self.timeout:
            try:
                response = self.session.get(working_endpoint, timeout=10)
                response.raise_for_status()

                data = response.json()
                status = data.get("status", "").lower()

                logger.debug("Job status: %s", status)

                # Report progress (estimate based on elapsed time)
                if progress_callback:
                    elapsed = time.time() - start_time
                    # Progress from 0.2 to 0.9 based on time elapsed
                    progress = min(0.2 + (elapsed / self.timeout) * 0.7, 0.9)
                    progress_callback(f"Generating video ({status})", progress)

                # Check for completion
                if status in ("completed", "done", "success", "finished"):
                    video_url = (
                        data.get("video_url") or
                        data.get("url") or
                        data.get("result_url") or
                        data.get("output")
                    )
                    if video_url:
                        return video_url

                # Check for failure
                if status in ("failed", "error", "cancelled"):
                    error = data.get("error", "Generation failed")
                    logger.error("Generation failed: %s", error)
                    return None

                # Check for rate limiting
                if status == "rate_limited":
                    logger.warning("Rate limited during generation")
                    return None

                # Still processing, wait and retry
                poll_count += 1
                time.sleep(self.poll_interval)

            except requests.exceptions.RequestException as e:
                logger.warning("Status check failed: %s", e)
                time.sleep(self.poll_interval)

        logger.error("Generation timed out after %ds", self.timeout)
        return None

    def _download_video(self, video_url: str, output_path: Path) -> bool:
        """
        Download the generated video from URL.

        Args:
            video_url: URL of the generated video
            output_path: Where to save the video file

        Returns:
            True if download succeeded, False otherwise
        """
        try:
            logger.info("Downloading video from %s", video_url[:100])

            # Download with streaming to handle large files
            response = self.session.get(video_url, stream=True, timeout=60)
            response.raise_for_status()

            # Save to file
            with open(output_path, "wb") as f:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            # Verify file exists and has content
            if output_path.exists() and output_path.stat().st_size > 0:
                logger.info("Video downloaded: %s (%.2f MB)",
                           output_path.name,
                           output_path.stat().st_size / (1024 * 1024))
                return True
            else:
                logger.error("Downloaded file is empty or missing")
                return False

        except Exception as e:
            logger.error("Video download failed: %s", e)
            return False

    def test_connection(self) -> bool:
        """
        Test if the API connection works with current cookies.

        Returns:
            True if authentication works, False otherwise
        """
        try:
            # Try to access a profile or status endpoint
            test_endpoints = [
                f"{self.grok_url}/api/user/profile",
                f"{self.grok_url}/api/status",
                f"{self.api_base}/v1/status",
            ]

            for endpoint in test_endpoints:
                try:
                    response = self.session.get(endpoint, timeout=10)
                    if response.status_code in (200, 401, 403):
                        # 200 = authenticated, 401/403 = endpoint exists but auth issue
                        logger.info("API connection test: endpoint exists")
                        return response.status_code == 200
                except:
                    continue

            logger.warning("No test endpoint responded")
            return False

        except Exception as e:
            logger.error("Connection test failed: %s", e)
            return False
