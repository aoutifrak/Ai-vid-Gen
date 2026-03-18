"""
frame_extractor.py — Extract frames from video clips using ffmpeg.

Used to grab reference frames that are fed to Grok when generating
continuation clips for visual consistency.
"""

import logging
import subprocess
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)


def _get_video_duration(video_path: str | Path) -> float:
    """Get video duration in seconds using ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path),
    ]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30
        )
        return float(result.stdout.strip())
    except Exception as e:
        logger.warning("Could not get duration for %s: %s", video_path, e)
        return 0.0


def extract_last_frame(
    video_path: str | Path,
    output_path: str | Path | None = None,
    offset_from_end: float = 1.0,
) -> Path | None:
    """
    Extract a frame near the end of a video file.

    Args:
        video_path: Path to the source video.
        output_path: Where to save the frame JPG.
        offset_from_end: Seconds before the end to grab the frame.

    Returns:
        Path to the extracted frame JPG, or None on failure.
    """
    video_path = Path(video_path)
    if not video_path.exists():
        logger.error("Video not found: %s", video_path)
        return None

    if output_path is None:
        output_path = video_path.parent / f"{video_path.stem}_lastframe.jpg"
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    duration = _get_video_duration(video_path)
    if duration <= 0:
        logger.error("Invalid duration (%.2f) for %s", duration, video_path)
        return None

    seek_time = max(0, duration - offset_from_end)

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{seek_time:.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-q:v", "2",
        str(output_path),
    ]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            logger.error("ffmpeg failed: %s", result.stderr[:500])
            return None

        if output_path.exists() and output_path.stat().st_size > 0:
            logger.info(
                "Extracted last frame: %s (%.2fKB)",
                output_path.name, output_path.stat().st_size / 1024,
            )
            return output_path
        else:
            logger.error("Frame file not created or empty: %s", output_path)
            return None
    except subprocess.TimeoutExpired:
        logger.error("Frame extraction timed out for %s", video_path)
        return None
    except Exception as e:
        logger.error("Frame extraction error: %s", e)
        return None


def extract_key_frames(
    video_path: str | Path,
    output_dir: str | Path | None = None,
    first_offset: float = 0.5,
    last_offset: float = 1.0,
) -> list[Path]:
    """
    Extract the last frame from a video for visual continuity reference.

    Only the final frame (``last_offset`` seconds before the end) is
    extracted and returned.  The ``first_offset`` parameter is accepted
    for API compatibility but is currently unused.

    Args:
        video_path: Path to the source video.
        output_dir: Directory to save frames. Defaults to video's parent.
        first_offset: Unused — kept for backward-compatible call-sites.
        last_offset: Seconds before end to grab the reference frame.

    Returns:
        List of Paths to extracted frame JPGs (at most 1 element).
    """
    video_path = Path(video_path)
    if not video_path.exists():
        logger.error("Video not found: %s", video_path)
        return []

    if output_dir is None:
        output_dir = video_path.parent
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    duration = _get_video_duration(video_path)
    if duration <= 0:
        logger.error("Invalid duration (%.2f) for %s", duration, video_path)
        return []

    stem = video_path.stem

    last_ts = max(0, duration - last_offset)

    # Only extract the last frame for continuity reference
    timestamps = [(last_ts, "last")]

    frames: list[Path] = []
    for ts, label in timestamps:
        out_path = output_dir / f"{stem}_frame_{label}.jpg"
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{ts:.3f}",
            "-i", str(video_path),
            "-frames:v", "1",
            "-q:v", "2",
            str(out_path),
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                logger.info(
                    "Extracted %s frame at %.2fs: %s (%.2fKB)",
                    label, ts, out_path.name, out_path.stat().st_size / 1024,
                )
                frames.append(out_path)
            else:
                logger.warning("Failed to extract %s frame at %.2fs", label, ts)
        except Exception as e:
            logger.warning("Frame extraction error for %s at %.2fs: %s", video_path, ts, e)

    logger.info(
        "Extracted %d key frames from %s (duration %.2fs)",
        len(frames), video_path.name, duration,
    )
    return frames


def check_ffmpeg() -> bool:
    """Verify ffmpeg and ffprobe are available."""
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            logger.error("%s not found in PATH", tool)
            return False
    return True
