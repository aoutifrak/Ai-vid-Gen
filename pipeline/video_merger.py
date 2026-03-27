"""
video_merger.py — Concatenate all scene clips into the final output video.

Uses ffmpeg concat demuxer for fast, lossless merging when codecs match,
or re-encodes to ensure consistent resolution/fps across all clips.
"""

import logging
import subprocess
import tempfile
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


def merge_clips(
    clip_paths: List[str | Path],
    output_path: str | Path,
    resolution: str = "1920x1080",
    fps: int = 30,
    force_reencode: bool = True,
) -> Optional[Path]:
    """
    Merge a list of video clips into a single output file.

    Args:
        clip_paths: Ordered list of clip file paths.
        output_path: Where to write the final merged video.
        resolution: Target resolution as "WxH".
        fps: Target frames per second.
        force_reencode: If True, re-encode all clips to ensure
                        consistent codec/resolution/fps. If False,
                        attempt fast concat demuxer.

    Returns:
        Path to the merged video, or None on failure.
    """
    if not clip_paths:
        logger.error("No clips to merge")
        return None

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # Validate all clips exist
    valid_clips = []
    for p in clip_paths:
        p = Path(p)
        if p.exists() and p.stat().st_size > 0:
            valid_clips.append(p)
        else:
            logger.warning("Skipping missing/empty clip: %s", p)

    if not valid_clips:
        logger.error("No valid clips found to merge")
        return None

    logger.info("Merging %d clips → %s", len(valid_clips), output_path)

    if len(valid_clips) == 1:
        return _single_clip_copy(valid_clips[0], output_path, resolution, fps)

    if force_reencode:
        return _merge_reencode(valid_clips, output_path, resolution, fps)
    else:
        return _merge_concat_demuxer(valid_clips, output_path)


def _single_clip_copy(
    clip: Path, output: Path, resolution: str, fps: int
) -> Optional[Path]:
    """Handle the trivial case of a single clip — re-encode to target specs."""
    w, h = resolution.split("x")
    cmd = [
        "ffmpeg", "-y",
        "-i", str(clip),
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2",
        "-r", str(fps),
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(output),
    ]
    return _run_ffmpeg(cmd, output)


def _merge_reencode(
    clips: List[Path], output: Path, resolution: str, fps: int
) -> Optional[Path]:
    """
    Merge clips by re-encoding everything to uniform specs.

    Uses ffmpeg filter_complex with concat filter for reliable merging
    even when source clips have different codecs/resolutions/fps.
    """
    w, h = resolution.split("x")
    n = len(clips)

    # Build filter_complex: normalize each input, then concat
    # Use 0:v:0 to select only the main video stream and skip
    # embedded thumbnails / album art that Grok videos may contain.
    filter_parts = []
    concat_inputs = []
    for i in range(n):
        filter_parts.append(
            f"[{i}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},"
            f"setsar=1[v{i}]"
        )
        concat_inputs.append(f"[v{i}]")

    # Try merge WITH audio first (Grok videos include narration/sound)
    result = _try_merge_with_audio(clips, output, w, h, fps, n)
    if result:
        return result
    # Fallback to video-only if audio merge fails
    logger.warning("Audio merge failed, falling back to video-only")
    return _merge_video_only(clips, output, w, h, fps, n)


def _try_merge_with_audio(
    clips: List[Path], output: Path, w: str, h: str, fps: int, n: int
) -> Optional[Path]:
    """Attempt merge with both video and audio streams.
    
    Each clip gets its video normalized and audio passed through.
    Uses per-segment concat input ordering: [v0][a0][v1][a1]...
    
    If any clip lacks audio, generates silence for that clip so
    the concat still works.
    """
    filter_parts = []
    concat_inputs = []  # interleaved: [v0][a0][v1][a1]...

    for i in range(n):
        # Video: scale + pad + fps
        filter_parts.append(
            f"[{i}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},"
            f"setsar=1[v{i}]"
        )

        has_a = _check_has_audio(clips[i])
        if has_a:
            # Resample existing audio to uniform format
            filter_parts.append(
                f"[{i}:a:0]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]"
            )
        else:
            # Generate silence matching the video duration
            dur = _get_clip_duration(clips[i])
            if dur <= 0:
                dur = 7.0  # fallback
            filter_parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{dur}[a{i}]"
            )

        concat_inputs.append(f"[v{i}][a{i}]")

    filter_complex = "; ".join(filter_parts)
    filter_complex += (
        f"; {''.join(concat_inputs)}"
        f"concat=n={n}:v=1:a=1[outv][outa]"
    )

    cmd = ["ffmpeg", "-y"]
    for clip in clips:
        cmd.extend(["-i", str(clip)])
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[outv]", "-map", "[outa]",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart",
        str(output),
    ])

    return _run_ffmpeg(cmd, output)


def _check_has_audio(video_path: Path) -> bool:
    """Check if a video file contains an audio stream."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0",
        str(video_path),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return "audio" in r.stdout.lower()
    except Exception:
        return False


def _get_clip_duration(video_path: Path) -> float:
    """Get duration of a video file in seconds."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        str(video_path),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return float(r.stdout.strip())
    except Exception:
        return 0.0


def _merge_video_only(
    clips: List[Path], output: Path, w: str, h: str, fps: int, n: int
) -> Optional[Path]:
    """Merge video-only (no audio)."""
    filter_parts = []
    concat_inputs = []
    for i in range(n):
        filter_parts.append(
            f"[{i}:v:0]scale={w}:{h}:force_original_aspect_ratio=decrease,"
            f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,fps={fps},"
            f"setsar=1[v{i}]"
        )
        concat_inputs.append(f"[v{i}]")

    filter_complex = "; ".join(filter_parts)
    filter_complex += f"; {''.join(concat_inputs)}concat=n={n}:v=1:a=0[outv]"

    cmd = ["ffmpeg", "-y"]
    for clip in clips:
        cmd.extend(["-i", str(clip)])
    cmd.extend([
        "-filter_complex", filter_complex,
        "-map", "[outv]",
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-movflags", "+faststart",
        str(output),
    ])

    return _run_ffmpeg(cmd, output)


def _merge_concat_demuxer(
    clips: List[Path], output: Path
) -> Optional[Path]:
    """
    Fast concat using ffmpeg concat demuxer (no re-encode).
    Only works if all clips have identical codec, resolution, fps.
    """
    # Write concat list file
    concat_file = output.parent / ".concat_list.txt"
    with open(concat_file, "w") as f:
        for clip in clips:
            f.write(f"file '{clip.resolve()}'\n")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_file),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output),
    ]

    result = _run_ffmpeg(cmd, output)

    # Clean up concat list
    try:
        concat_file.unlink()
    except Exception:
        pass

    return result


def _run_ffmpeg(cmd: list, output: Path) -> Optional[Path]:
    """Run an ffmpeg command and return output path on success."""
    logger.debug("Running: %s", " ".join(cmd[:10]) + "...")
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=600,  # 10 min max
        )
        if result.returncode != 0:
            logger.error("ffmpeg error: %s", result.stderr[-1000:])
            return None

        if output.exists() and output.stat().st_size > 0:
            size_mb = output.stat().st_size / (1024 * 1024)
            logger.info("Merged video: %s (%.1f MB)", output.name, size_mb)
            return output
        else:
            logger.error("Output file missing or empty: %s", output)
            return None

    except subprocess.TimeoutExpired:
        logger.error("ffmpeg merge timed out after 600s")
        return None
    except Exception as e:
        logger.error("Merge error: %s", e)
        return None


def trim_to_duration(
    input_path: str | Path,
    output_path: str | Path,
    max_seconds: float = 8.0,
) -> Optional[Path]:
    """
    Trim a video to the first ``max_seconds`` using stream copy (fast).

    Returns the output path on success, or None on failure.
    """
    input_path = Path(input_path)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not input_path.exists() or input_path.stat().st_size == 0:
        logger.error("Cannot trim — input missing or empty: %s", input_path)
        return None

    cmd = [
        "ffmpeg", "-y",
        "-i", str(input_path),
        "-t", str(max_seconds),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_path),
    ]
    return _run_ffmpeg(cmd, output_path)


def get_video_info(video_path: str | Path) -> dict:
    """Get basic info (duration, resolution, fps) for a video file."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate,duration",
        "-show_entries", "format=duration",
        "-of", "json",
        str(video_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        import json
        data = json.loads(result.stdout)
        stream = data.get("streams", [{}])[0]
        fmt = data.get("format", {})
        return {
            "width": stream.get("width"),
            "height": stream.get("height"),
            "fps": stream.get("r_frame_rate"),
            "duration": float(fmt.get("duration", stream.get("duration", 0))),
        }
    except Exception as e:
        logger.error("Could not get video info: %s", e)
        return {}
