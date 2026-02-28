"""
video_downloader.py — Download and prepare video clips using yt-dlp + ffmpeg.

Downloads Reddit video posts, trims them to acceptable length, and
normalises resolution/codec so they can be cleanly concatenated later.
"""

import os
import logging
import subprocess
import shutil
import tempfile
from pathlib import Path

from yt_dlp import YoutubeDL

from pipeline.config import (
    CLIPS_DIR,
    MIN_CLIP_DURATION,
    MAX_CLIP_DURATION,
    OUTPUT_RESOLUTION,
    OUTPUT_FPS,
    DOWNLOAD_MAX_HEIGHT,
)
from pipeline.gluetun_proxy import get_proxy_session

logger = logging.getLogger(__name__)


def _get_duration(filepath: str) -> float:
    """Probe a media file's duration in seconds using ffprobe."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v", "quiet",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                filepath,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def download_video(video_url: str, post_id: str) -> str | None:
    """
    Download a single video using yt-dlp.
    Returns the local file path or None on failure.

    Strategy:
      1. Try bestvideo+bestaudio (needed for Reddit DASH/HLS videos)
      2. Fall back to best single stream
      3. Fall back to the v.redd.it fallback URL (video-only, no audio)
    """
    output_template = str(CLIPS_DIR / f"{post_id}.%(ext)s")

    # Check if we already downloaded this one
    for existing in CLIPS_DIR.glob(f"{post_id}.*"):
        if existing.suffix in (".mp4", ".webm", ".mkv") and "_norm" not in existing.stem:
            logger.info("  Already downloaded: %s", existing.name)
            return str(existing)

    _base_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
    }

    # Get proxy URL for yt-dlp (Gluetun VPN — bypasses Reddit IP blocks)
    _proxy_url = None
    try:
        _sess = get_proxy_session()
        _proxy_url = _sess.proxies.get("https") or _sess.proxies.get("http") or None
    except Exception:
        pass

    # --- Attempt 1: bestvideo + bestaudio (for Reddit DASH/HLS) ---
    format_priorities = [
        f"bestvideo[height<={DOWNLOAD_MAX_HEIGHT}]+bestaudio/best",
        f"best[height<={DOWNLOAD_MAX_HEIGHT}]/best",
        "best",
    ]

    for fmt in format_priorities:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "ignoreerrors": False,
            "outtmpl": output_template,
            "format": fmt,
            "merge_output_format": "mp4",
            "retries": 3,
            "fragment_retries": 3,
            "http_headers": _base_headers,
            "socket_timeout": 30,
            "extractor_retries": 2,
        }

        if _proxy_url:
            ydl_opts["proxy"] = _proxy_url

        try:
            with YoutubeDL(ydl_opts) as ydl:
                ydl.download([video_url])

            # Find the downloaded file
            for f in CLIPS_DIR.glob(f"{post_id}.*"):
                if f.suffix in (".mp4", ".webm", ".mkv") and "_norm" not in f.stem:
                    if f.suffix == ".mp4.part":
                        continue
                    size_mb = f.stat().st_size / 1e6
                    if size_mb < 0.01:
                        # Empty/tiny file — delete and try next format
                        f.unlink(missing_ok=True)
                        continue
                    logger.info("  Downloaded: %s (%.1f MB, fmt=%s)", f.name, size_mb, fmt)
                    return str(f)

        except Exception as e:
            logger.debug("  Format '%s' failed for %s: %s", fmt, post_id, str(e)[:120])
            # Clean up any partial files
            for f in CLIPS_DIR.glob(f"{post_id}.*"):
                if ".part" in f.name or f.stat().st_size < 1024:
                    f.unlink(missing_ok=True)
            continue

    logger.error("  All download attempts failed for %s", video_url[:80])
    return None


def normalise_clip(
    input_path: str,
    post_id: str,
    max_duration: float = MAX_CLIP_DURATION,
) -> str | None:
    """
    Normalise a video clip:
    - Trim to max_duration seconds
    - Scale to target resolution (pad with black bars if aspect ratio differs)
    - Set constant framerate
    - Re-encode to H.264/AAC for clean concatenation

    Returns path to the normalised clip or None.
    """
    if not shutil.which("ffmpeg"):
        logger.error("ffmpeg not found — cannot normalise clips.")
        return None

    norm_path = str(CLIPS_DIR / f"{post_id}_norm.mp4")
    if os.path.exists(norm_path):
        return norm_path

    duration = _get_duration(input_path)
    if duration < MIN_CLIP_DURATION:
        logger.warning("  Clip too short (%.1fs) — skipping %s", duration, post_id)
        return None

    # Parse resolution
    w, h = OUTPUT_RESOLUTION.split("x")

    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i", input_path,
        ]

        # Trim if too long
        if duration > max_duration:
            cmd.extend(["-t", str(max_duration)])

        cmd.extend([
            # Scale + pad to exact target resolution
            "-vf", (
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
                f"fps={OUTPUT_FPS}"
            ),
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-c:a", "aac",
            "-ar", "44100",
            "-ac", "2",
            "-b:a", "128k",
            "-movflags", "+faststart",
            "-shortest",
            norm_path,
        ])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            logger.error("  ffmpeg normalise failed for %s:\n%s", post_id, result.stderr[-500:])
            return None

        final_dur = _get_duration(norm_path)
        logger.info("  Normalised: %s (%.1fs)", os.path.basename(norm_path), final_dur)
        return norm_path

    except Exception as e:
        logger.error("  Normalise error for %s: %s", post_id, e)
        return None


def download_and_prepare(post: dict) -> dict | None:
    """
    Full pipeline for a single post: download → normalise.
    Returns the post dict with added 'clip_path' and 'clip_duration', or None.

    Tries the primary video_url first, then falls back to
    fallback_video_url (v.redd.it direct link) if available.
    """
    post_id = post["post_id"]
    video_url = post["video_url"]
    fallback_url = post.get("fallback_video_url", "")

    logger.info("Downloading %s: %s", post_id, post["title"][:60])

    # Step 1: Download — try primary URL first
    raw_path = download_video(video_url, post_id)

    # If primary failed and we have a fallback, try that
    if not raw_path and fallback_url:
        logger.info("  Retrying with fallback URL for %s ...", post_id)
        raw_path = download_video(fallback_url, post_id)

    if not raw_path:
        return None

    # Step 2: Normalise
    norm_path = normalise_clip(raw_path, post_id)
    if not norm_path:
        return None

    post["clip_path"] = norm_path
    post["clip_duration"] = _get_duration(norm_path)
    return post
