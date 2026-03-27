"""
config.py — Central configuration for the cinematic video generation pipeline.

Provides PROJECT_ROOT and loads config.json for pipeline settings.
Legacy .env values are preserved for backward compatibility with
existing modules (uploaders, etc.) that may still reference them.
"""

import os
import json
from pathlib import Path
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Load .env from project root (for legacy settings & secrets)
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# ---------------------------------------------------------------------------
# Config.json — primary configuration for the new pipeline
# ---------------------------------------------------------------------------
_CONFIG_FILE = PROJECT_ROOT / "config.json"
_config_cache = None


def get_config() -> dict:
    """Load and cache config.json."""
    global _config_cache
    if _config_cache is not None:
        return _config_cache

    defaults = {
        "resolution": "1920x1080",
        "fps": 30,
        "output_path": "output/final_video.mp4",
        "clip_duration": 7,
        "transition_enabled": False,
        "transition_duration": 2,
        "temp_dir": "data/temp_clips",
        "frames_dir": "data/frames",
        "grok_url": "https://grok.com",
        "grok_model": "grok-3",
        "grok_trim_seconds": 0,
        "grok_cookie_ttl": 604800,
        "chrome_headless": True,
        "chrome_profile": "arena_default",
        "docker_chrome": False,
        "cdp_host": "127.0.0.1",
        "cdp_port": 9222,
        "download_timeout": 120,
        "generation_timeout": 300,
        "max_retries": 3,
        "resume_enabled": True,
        "video_generator": "arena",
        "arena_url": "https://arena.ai",
        "arena_cdp_port": 9224,
        "arena_trim_seconds": 8,
        "arena_auto_create_accounts": True,
        "arena_account_cooldown": 86400,
        "arena_profile": "arena_default",
        "arena_recaptcha_provider": "auto",
        "grok_narration": False,
        "tts_enabled": True,
        "tts_language": "",
        "tts_voice": "",
        "merge_clips": True,
    }
    if _CONFIG_FILE.exists():
        with open(_CONFIG_FILE, "r") as f:
            data = json.load(f)
        defaults.update(data)
    _config_cache = defaults
    return defaults


# ---------------------------------------------------------------------------
# Quick-access config values
# ---------------------------------------------------------------------------
def _cfg(key, default=None):
    return get_config().get(key, default)


OUTPUT_RESOLUTION = _cfg("resolution", "1920x1080")
OUTPUT_FPS = _cfg("fps", 30)
CLIP_DURATION = _cfg("clip_duration", 7)

# Derived width/height
OUTPUT_WIDTH, OUTPUT_HEIGHT = (int(x) for x in OUTPUT_RESOLUTION.split("x"))

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
DATA_DIR = PROJECT_ROOT / "data"
CLIPS_DIR = PROJECT_ROOT / _cfg("temp_dir", "data/temp_clips")
FRAMES_DIR = PROJECT_ROOT / _cfg("frames_dir", "data/frames")
OUTPUT_DIR = PROJECT_ROOT / "output"

# Ensure directories exist
for d in (DATA_DIR, CLIPS_DIR, FRAMES_DIR, OUTPUT_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE = PROJECT_ROOT / "pipeline.log"

# ---------------------------------------------------------------------------
# Legacy settings (kept for backward compatibility with uploaders)
# ---------------------------------------------------------------------------
# Upload Settings
YOUTUBE_ENABLED = os.getenv("YOUTUBE_ENABLED", "false").lower() == "true"
YOUTUBE_CHANNEL = os.getenv("YOUTUBE_CHANNEL", "default")
YOUTUBE_PRIVACY = os.getenv("YOUTUBE_PRIVACY", "PUBLIC")
TIKTOK_ENABLED = os.getenv("TIKTOK_ENABLED", "false").lower() == "true"
TIKTOK_ACCOUNT = os.getenv("TIKTOK_ACCOUNT", "default")
FACEBOOK_ENABLED = os.getenv("FACEBOOK_ENABLED", "false").lower() == "true"
FACEBOOK_PAGE = os.getenv("FACEBOOK_PAGE", "default")

# Legacy values (may be used by old modules if still present)
TARGET_DURATION_SECONDS = int(os.getenv("TARGET_DURATION", "600"))
MIN_CLIP_DURATION = int(os.getenv("MIN_CLIP_DURATION", "5"))
LOOP_DELAY_SECONDS = int(os.getenv("LOOP_DELAY", "60"))
