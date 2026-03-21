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
        "chrome_headless": True,
        "chrome_profile": "grok_default",
        "docker_chrome": False,
        "cdp_host": "127.0.0.1",
        "cdp_port": 9222,
        "download_timeout": 120,
        "generation_timeout": 300,
        "max_retries": 3,
        "resume_enabled": True,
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
# Database / storage paths
# ---------------------------------------------------------------------------
DB_FILE = DATA_DIR / "videos_db.json"
THUMBNAIL_DIR = PROJECT_ROOT / "output" / "thumbnails"
NARRATION_DIR = DATA_DIR / "narration"
HOOK_CLIPS_DIR = DATA_DIR / "hook_clips"
SHORTS_CSV = DATA_DIR / "shorts.csv"

# Ensure extra directories exist
for _d in (THUMBNAIL_DIR, NARRATION_DIR, HOOK_CLIPS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Video clip constraints
# ---------------------------------------------------------------------------
MIN_CLIP_DURATION = int(os.getenv("MIN_CLIP_DURATION", "5"))
MAX_CLIP_DURATION = int(os.getenv("MAX_CLIP_DURATION", "60"))
DOWNLOAD_MAX_HEIGHT = int(os.getenv("DOWNLOAD_MAX_HEIGHT", "1080"))

# ---------------------------------------------------------------------------
# Reddit fetcher settings
# ---------------------------------------------------------------------------
SUBREDDITS = os.getenv("SUBREDDITS", "mildlyinteresting,interestingasfuck,nextfuckinglevel").split(",")
MIN_UPVOTES = int(os.getenv("MIN_UPVOTES", "1000"))
MAX_POSTS_PER_SUBREDDIT = int(os.getenv("MAX_POSTS_PER_SUBREDDIT", "25"))
REDDIT_SORTS = os.getenv("REDDIT_SORTS", "hot,top").split(",")
REDDIT_TIME_FILTERS = os.getenv("REDDIT_TIME_FILTERS", "day,week").split(",")

# ---------------------------------------------------------------------------
# Text-to-speech settings
# ---------------------------------------------------------------------------
TTS_ENGINE = os.getenv("TTS_ENGINE", "edge")
TTS_LANGUAGE = os.getenv("TTS_LANGUAGE", "en")
TTS_SLOW = os.getenv("TTS_SLOW", "false").lower() == "true"
TTS_VOICE = os.getenv("TTS_VOICE", "en-US-AriaNeural")
TTS_KOKORO_VOICE = os.getenv("TTS_KOKORO_VOICE", "af_sky")

# ---------------------------------------------------------------------------
# Translation settings
# ---------------------------------------------------------------------------
LANGUAGE = os.getenv("LANGUAGE", "en")

# ---------------------------------------------------------------------------
# Background music settings
# ---------------------------------------------------------------------------
BG_MUSIC_ENABLED = os.getenv("BG_MUSIC_ENABLED", "false").lower() == "true"
BG_MUSIC_VOLUME = float(os.getenv("BG_MUSIC_VOLUME", "0.08"))
BG_MUSIC_FOLDER = os.getenv("BG_MUSIC_FOLDER", "")
BG_MUSIC_TYPE = os.getenv("BG_MUSIC_TYPE", "ambient")
FREEBGMUSIC_API_KEY = os.getenv("FREEBGMUSIC_API_KEY", "")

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
LOOP_DELAY_SECONDS = int(os.getenv("LOOP_DELAY", "60"))
