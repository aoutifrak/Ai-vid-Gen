"""
video_generator_factory.py — Factory for creating video generator instances.

Supports backend selection via config or explicit parameter.
Available backends: chrome, arena, g4f, veo3
"""

import logging
from typing import Optional, Union

from pipeline.config import get_config, CLIPS_DIR

logger = logging.getLogger(__name__)


def create_video_generator(
    backend: Optional[str] = None,
    **kwargs
):
    """
    Create a video generator instance based on backend selection.

    Args:
        backend: "chrome", "arena", "g4f", or "veo3". If None, uses config.video_backend
        **kwargs: Additional arguments passed to the generator constructor
            - profile_name: Chrome profile name (chrome/arena only)
            - headless: Run browser headless (chrome/arena only)
            - download_dir: Directory for downloaded clips

    Returns:
        Video generator instance with compatible interface:
        - start_browser() / stop_browser()
        - apply_account_cookies(cookies)
        - generate_clip(prompt_text, output_path, reference_frames, clip_duration)
        - Returns GenerationResult with success, video_path, error, etc.
    """
    config = get_config()
    backend = backend or config.get("video_backend", "chrome")
    backend = backend.lower()

    download_dir = kwargs.get("download_dir", str(CLIPS_DIR))

    if backend == "arena":
        from pipeline.arena_scraper_tool import ArenaScraperTool
        generator = ArenaScraperTool(
            profile_name=kwargs.get("profile_name", config.get("arena_profile", "arena_default")),
            headless=kwargs.get("headless", config.get("arena_headless", False)),
            arena_url=config.get("arena_url", "https://arena.ai"),
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=download_dir,
            cdp_host=config.get("cdp_host", "127.0.0.1"),
            cdp_port=config.get("cdp_port", 9222),
            docker_chrome=config.get("docker_chrome", False),
        )
        logger.info("Created ArenaScraperTool (profile=%s, headless=%s)",
                   kwargs.get("profile_name", config.get("arena_profile")),
                   kwargs.get("headless", config.get("arena_headless")))
        return generator

    elif backend == "chrome":
        from pipeline.chrome_video_generator import ChromeVideoGenerator
        generator = ChromeVideoGenerator(
            profile_name=kwargs.get("profile_name", config.get("chrome_profile", "grok_default")),
            headless=kwargs.get("headless", config.get("chrome_headless", False)),
            grok_url=config.get("grok_url", "https://grok.com"),
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=download_dir,
            cdp_host=config.get("cdp_host", "127.0.0.1"),
            cdp_port=config.get("cdp_port", 9222),
            docker_chrome=config.get("docker_chrome", False),
        )
        logger.info("Created ChromeVideoGenerator (profile=%s, headless=%s)",
                   kwargs.get("profile_name", config.get("chrome_profile")),
                   kwargs.get("headless", config.get("chrome_headless")))
        return generator

    elif backend == "g4f":
        from pipeline.g4f_video_generator import G4fVideoGenerator
        generator = G4fVideoGenerator(
            model=config.get("g4f_model", ""),
            provider=config.get("g4f_provider", "Video"),
            output_dir=download_dir,
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_timeout=config.get("g4f_download_timeout", 120),
        )
        logger.info("Created G4fVideoGenerator (model=%s)", config.get("g4f_model", "auto"))
        return generator

    elif backend == "veo3":
        from pipeline.veo3_client import Veo3Client
        generator = Veo3Client(
            model=config.get("veo3_model", "veo-3.0-generate-001"),
            aspect_ratio=config.get("veo3_aspect_ratio", "16:9"),
            resolution=config.get("veo3_resolution", "720p"),
            duration_seconds=config.get("clip_duration", 7),
            output_dir=download_dir,
            max_retries=config.get("max_retries", 3),
            poll_interval=config.get("veo3_poll_interval", 10),
        )
        logger.info("Created Veo3Client (model=%s)", config.get("veo3_model"))
        return generator

    else:
        raise ValueError(f"Unknown video backend: '{backend}'. Use 'arena', 'chrome', 'g4f', or 'veo3'")


def get_available_backends() -> dict:
    """
    Check which video backends are available.

    Returns:
        dict with backend names as keys and availability (bool) as values.
    """
    import os

    backends = {
        "arena": True,   # Always available (browser-based)
        "chrome": True,  # Always available (browser-based)
        "g4f": False,
        "veo3": False,
    }

    # Check g4f
    try:
        from g4f.client import Client
        backends["g4f"] = True
    except ImportError:
        pass

    # Check veo3
    try:
        from google import genai
        backends["veo3"] = bool(os.getenv("GOOGLE_API_KEY"))
    except ImportError:
        pass

    return backends
