"""
video_assembler.py — Assemble the final compilation video.

Takes prepared clips, narration audio, and a thumbnail/hook intro,
then combines them into a single ~10-minute MP4 with:
  - Thumbnail + hook clip at the very beginning
  - Smooth crossfade transitions between clips
  - Narration audio overlaid on each clip
  - Title overlay on each clip
"""

import os
import logging
import subprocess
import tempfile
import requests
from pathlib import Path

from pipeline.config import (
    OUTPUT_DIR,
    OUTPUT_RESOLUTION,
    OUTPUT_FPS,
    TARGET_DURATION_SECONDS,
    THUMBNAIL_DIR,
    HOOK_CLIPS_DIR,
    SHORTS_CSV,
    BG_MUSIC_ENABLED,
    BG_MUSIC_VOLUME,
    BG_MUSIC_FOLDER,
    BG_MUSIC_TYPE,
    FREEBGMUSIC_API_KEY,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Background Music (ported from CPA-Video)
# ---------------------------------------------------------------------------

def _search_freebgmusic(query: str) -> str | None:
    """Search FreeBGMusic API for a background track. Returns download URL."""
    if not FREEBGMUSIC_API_KEY:
        return None

    def _do_search(term):
        try:
            resp = requests.get(
                "https://freebgmusic.info/api/v1/tracks",
                headers={"X-API-Key": FREEBGMUSIC_API_KEY},
                params={"search": term, "sort": "popular", "per_page": 5},
                timeout=30,
            )
            resp.raise_for_status()
            tracks = resp.json().get("data", [])
            if tracks:
                t = tracks[0]
                url = t.get("file_path")
                if url:
                    logger.info("🎵 Found BG music: %s by %s", t.get("title"), t.get("artist"))
                    return url
        except Exception as e:
            logger.debug("FreeBGMusic search error: %s", e)
        return None

    url = _do_search(query)
    if not url and " " in query:
        for word in query.split():
            if len(word) > 2:
                url = _do_search(word)
                if url:
                    break
    return url


def _download_bg_music(url: str, duration: float = None) -> str | None:
    """Download background music from URL, caching locally."""
    import hashlib
    hash_key = hashlib.md5(f"{url}_{duration}".encode()).hexdigest()[:12]
    local_file = str(BG_MUSIC_FOLDER / f"bg_music_{hash_key}.mp3")

    if os.path.exists(local_file):
        logger.debug("Using cached BG music: %s", local_file)
        return local_file

    try:
        if duration:
            cmd = [
                "ffmpeg", "-y",
                "-t", str(duration + 5),
                "-i", url,
                "-acodec", "libmp3lame", "-ab", "128k",
                "-ar", "44100", "-ac", "2",
                local_file,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode == 0 and os.path.exists(local_file):
                logger.info("🎵 Background music downloaded (%.0fs)", duration)
                return local_file

        # Fallback: full download via requests
        resp = requests.get(url, timeout=120, stream=True)
        resp.raise_for_status()
        with open(local_file, "wb") as f:
            for chunk in resp.iter_content(8192):
                f.write(chunk)
        logger.info("🎵 Background music saved: %s", local_file)
        return local_file
    except Exception as e:
        logger.warning("BG music download failed: %s", e)
        return None


def _get_or_download_bg_music(duration: float) -> str | None:
    """Get background music: check local cache, then search API."""
    # Check for any existing local music file first
    if BG_MUSIC_FOLDER.exists():
        existing = list(BG_MUSIC_FOLDER.glob("*.mp3"))
        if existing:
            logger.debug("Using existing local BG music: %s", existing[0])
            return str(existing[0])

    # Search and download from FreeBGMusic API
    if FREEBGMUSIC_API_KEY and BG_MUSIC_TYPE:
        url = _search_freebgmusic(BG_MUSIC_TYPE)
        if url:
            return _download_bg_music(url, duration)

    return None


def _mix_bg_music_into_video(video_path: str, output_path: str, duration: float) -> str | None:
    """
    Mix background music into the final video at a low volume.
    The narration/original audio stays primary, BG music is ambient.
    """
    if not BG_MUSIC_ENABLED:
        return None

    music_path = _get_or_download_bg_music(duration)
    if not music_path:
        logger.info("No background music available — skipping.")
        return None

    try:
        # Mix: keep existing video audio at full volume, add BG music looped & ducked
        cmd = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-stream_loop", "-1",  # Loop music indefinitely
            "-i", music_path,
            "-filter_complex", (
                f"[1:a]volume={BG_MUSIC_VOLUME},afade=t=in:d=2,afade=t=out:st={duration - 3}:d=3[music];"
                f"[0:a][music]amix=inputs=2:duration=first:normalize=0[aout]"
            ),
            "-map", "0:v",
            "-map", "[aout]",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "192k",
            "-shortest",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode == 0:
            logger.info("🎵 Background music mixed at %d%% volume", int(BG_MUSIC_VOLUME * 100))
            return output_path
        else:
            logger.warning("BG music mix failed: %s", result.stderr[-300:])
            return None
    except Exception as e:
        logger.warning("BG music mix error: %s", e)
        return None


def _get_duration(filepath: str) -> float:
    """Get duration of a media file using ffprobe."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                filepath,
            ],
            capture_output=True, text=True, timeout=15,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def _pick_hook_intro() -> tuple[str | None, str | None]:
    """
    Pick a thumbnail image and a RANDOM hook clip from the YouTube Shorts
    extractor output to use as the video intro.

    Returns (thumbnail_path, hook_clip_path) or (None, None).
    """
    import random as _rnd

    thumbnail = None
    hook_clip = None

    # Find the best available thumbnail
    thumb_dir = Path(THUMBNAIL_DIR)
    if thumb_dir.exists():
        thumbs = sorted(thumb_dir.glob("*.jpg"), key=lambda p: p.stat().st_size, reverse=True)
        if thumbs:
            thumbnail = str(thumbs[0])

    # Pick a RANDOM hook clip (so every video starts differently)
    hook_dir = Path(HOOK_CLIPS_DIR)
    if hook_dir.exists():
        hooks = list(hook_dir.glob("*_hook.mp4"))
        if hooks:
            hook_clip = str(_rnd.choice(hooks))
            logger.info("🎣 Random hook clip: %s", Path(hook_clip).name)

    return thumbnail, hook_clip


def create_intro_clip(
    thumbnail_path: str | None,
    hook_clip_path: str | None,
    headline: str,
    output_path: str,
) -> str | None:
    """
    Create an intro clip using ONLY the hook video clip (no thumbnail).

    Returns path to the intro clip or None.
    """
    w, h = OUTPUT_RESOLUTION.split("x")

    if not hook_clip_path or not os.path.isfile(hook_clip_path):
        logger.warning("No hook clip available — skipping intro.")
        return None

    try:
        # Normalise the hook clip to match output resolution/fps + add silent audio
        cmd = [
            "ffmpeg", "-y",
            "-i", hook_clip_path,
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-vf", (
                f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,"
                f"fps={OUTPUT_FPS}"
            ),
            "-c:v", "libx264", "-preset", "fast",
            "-c:a", "aac", "-shortest",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode == 0:
            dur = _get_duration(output_path)
            logger.info("Intro hook clip created: %.1fs", dur)
            return output_path
        else:
            logger.warning("Hook clip normalise failed: %s", result.stderr[-300:])
            return None

    except Exception as e:
        logger.error("Intro creation error: %s", e)
        return None


def _has_audio_stream(filepath: str) -> bool:
    """Check if a media file contains at least one audio stream."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-select_streams", "a",
                "-show_entries", "stream=index",
                "-of", "csv=p=0",
                filepath,
            ],
            capture_output=True, text=True, timeout=10,
        )
        return bool(result.stdout.strip())
    except Exception:
        return False


def _boost_narration_audio(narration_path: str, output_path: str) -> str:
    """
    Pre-process narration audio: normalise loudness and boost volume
    so it's always clearly audible when mixed with video.
    Returns the path to the boosted audio (or original on failure).
    """
    try:
        cmd = [
            "ffmpeg", "-y",
            "-i", narration_path,
            "-af", (
                # Two-pass loudnorm to broadcast standard, then slight boost
                "loudnorm=I=-14:TP=-2:LRA=7,"
                "volume=1.5"
            ),
            "-ar", "44100",
            "-ac", "2",
            "-c:a", "aac",
            "-b:a", "192k",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode == 0:
            logger.debug("Narration audio boosted: %s", output_path)
            return output_path
        else:
            logger.warning("Narration boost failed, using original: %s", result.stderr[-200:])
            return narration_path
    except Exception:
        return narration_path


def overlay_narration(clip_path: str, narration_path: str, output_path: str) -> str | None:
    """
    Overlay narration audio on a video clip.

    Strategy:
      - Narration is the PRIMARY audio (loud and clear).
      - Original video audio is heavily ducked (background only).
      - Uses amix with normalize=0 to prevent automatic volume reduction.
      - Pre-boosts narration audio for consistent loudness.
    """
    if not narration_path or not os.path.isfile(narration_path):
        return clip_path  # No narration — return original

    try:
        # Step 1: Boost narration audio before mixing
        tmpdir = os.path.dirname(output_path)
        boosted_narr = os.path.join(tmpdir, os.path.basename(narration_path) + "_boosted.m4a")
        narration_path = _boost_narration_audio(narration_path, boosted_narr)

        has_audio = _has_audio_stream(clip_path)

        if has_audio:
            # Mix: original audio ducked to 10%, narration at full volume.
            # normalize=0 prevents amix from dividing by number of inputs.
            cmd = [
                "ffmpeg", "-y",
                "-i", clip_path,
                "-i", narration_path,
                "-filter_complex", (
                    "[0:a]volume=0.10[bg];"
                    "[1:a]volume=1.8,aresample=44100[narr];"
                    "[bg][narr]amix=inputs=2:duration=first:normalize=0[aout]"
                ),
                "-map", "0:v",
                "-map", "[aout]",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                output_path,
            ]
        else:
            # No original audio — use narration as sole audio track
            cmd = [
                "ffmpeg", "-y",
                "-i", clip_path,
                "-i", narration_path,
                "-map", "0:v",
                "-map", "1:a",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-shortest",
                output_path,
            ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            return output_path
        else:
            logger.warning("Narration overlay failed: %s", result.stderr[-300:])
            return clip_path  # Fall back to original
    except Exception as e:
        logger.warning("Narration overlay error: %s", e)
        return clip_path


def add_title_overlay(clip_path: str, title: str, output_path: str) -> str | None:
    """
    Burn a title/subtitle into the bottom of the video clip
    for the first 4 seconds (like a Reddit title overlay).
    """
    safe_title = title.replace("'", "'\\''").replace(":", "\\:").replace('"', '\\"')
    # Truncate long titles
    if len(safe_title) > 80:
        safe_title = safe_title[:77] + "..."

    try:
        cmd = [
            "ffmpeg", "-y",
            "-i", clip_path,
            "-vf", (
                f"drawtext=text='{safe_title}':"
                f"fontsize=28:fontcolor=white:borderw=2:bordercolor=black:"
                f"x=(w-text_w)/2:y=h-th-40:"
                f"enable='between(t,0,4)'"
            ),
            "-c:v", "libx264", "-preset", "fast", "-crf", "23",
            "-c:a", "copy",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if result.returncode == 0:
            return output_path
        else:
            logger.warning("Title overlay failed: %s", result.stderr[-300:])
            return clip_path
    except Exception as e:
        logger.warning("Title overlay error: %s", e)
        return clip_path


def assemble_compilation(
    clips: list[dict],
    headline: str,
    run_number: int,
    intro_narration_path: str | None = None,
    outro_narration_path: str | None = None,
) -> str | None:
    """
    Assemble the final compilation video.

    Args:
        clips: List of dicts with keys: clip_path, narration_path, title, post_id
        headline: The AI-generated headline for this compilation
        run_number: Sequential run number for filename
        intro_narration_path: Path to TTS audio for the intro voiceover
        outro_narration_path: Path to TTS audio for the outro voiceover

    Returns:
        Path to the final rendered MP4 or None.
    """
    if not clips:
        logger.error("No clips to assemble!")
        return None

    output_filename = f"compilation_{run_number:04d}.mp4"
    final_output = str(OUTPUT_DIR / output_filename)
    tmpdir = tempfile.mkdtemp(prefix="assembly_")

    try:
        # --- Step 1: Create intro from thumbnail + hook ---
        thumbnail, hook_clip = _pick_hook_intro()
        intro_path = os.path.join(tmpdir, "intro.mp4")
        intro = create_intro_clip(thumbnail, hook_clip, headline, intro_path)

        # --- Step 2: Process each clip (narration overlay + title burn) ---
        processed_clips = []

        if intro:
            # Overlay intro narration on the intro clip if available
            if intro_narration_path and os.path.isfile(intro_narration_path):
                intro_narrated = os.path.join(tmpdir, "intro_narrated.mp4")
                intro = overlay_narration(intro, intro_narration_path, intro_narrated) or intro
            processed_clips.append(intro)

        for i, clip in enumerate(clips):
            clip_path = clip["clip_path"]
            post_id = clip["post_id"]
            title = clip.get("title", "")

            # Overlay narration audio
            narr_path = clip.get("narration_path")
            if narr_path:
                narrated = os.path.join(tmpdir, f"{post_id}_narrated.mp4")
                clip_path = overlay_narration(clip_path, narr_path, narrated) or clip_path

            processed_clips.append(clip_path)
            logger.info("  Processed clip %d/%d: %s", i + 1, len(clips), post_id)

        # --- Step 2c: Create outro with narration ---
        if outro_narration_path and os.path.isfile(outro_narration_path):
            outro_clip_path = os.path.join(tmpdir, "outro.mp4")
            w, h = OUTPUT_RESOLUTION.split("x")
            # Create a 5-second black screen with "Thanks for watching" text
            safe_hl = headline.replace("'", "'\\''").replace(":", "\\:")
            cmd = [
                "ffmpeg", "-y",
                "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:d=5:r={OUTPUT_FPS}",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
                "-t", "5",
                "-vf", (
                    f"drawtext=text='Thanks for watching!':"
                    f"fontsize=42:fontcolor=white:"
                    f"x=(w-text_w)/2:y=(h-text_h)/2-30,"
                    f"drawtext=text='Like & Subscribe':"
                    f"fontsize=32:fontcolor=yellow:"
                    f"x=(w-text_w)/2:y=(h-text_h)/2+40"
                ),
                "-c:v", "libx264", "-preset", "fast",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest",
                outro_clip_path,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if result.returncode == 0:
                # Overlay outro narration
                outro_narrated = os.path.join(tmpdir, "outro_narrated.mp4")
                outro_final = overlay_narration(outro_clip_path, outro_narration_path, outro_narrated)
                if outro_final:
                    processed_clips.append(outro_final)
                else:
                    processed_clips.append(outro_clip_path)
            else:
                logger.warning("Outro clip creation failed: %s", result.stderr[-200:])

        if not processed_clips:
            logger.error("No processed clips — cannot assemble.")
            return None

        # --- Step 3: Concatenate all clips using ffmpeg concat demuxer ---
        concat_list = os.path.join(tmpdir, "concat_list.txt")
        with open(concat_list, "w") as f:
            for p in processed_clips:
                f.write(f"file '{p}'\n")

        logger.info("Concatenating %d clips into final video ...", len(processed_clips))

        # Step 3a: Concat all clips (intermediate file)
        raw_concat = os.path.join(tmpdir, "raw_concat.mp4")
        cmd = [
            "ffmpeg", "-y",
            "-f", "concat",
            "-safe", "0",
            "-i", concat_list,
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "22",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            raw_concat,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            logger.error("Final concat failed:\n%s", result.stderr[-500:])
            return None

        # Step 3b: Loudness-normalize the full video for consistent audio
        logger.info("Applying loudness normalization to final video ...")
        cmd = [
            "ffmpeg", "-y",
            "-i", raw_concat,
            "-c:v", "copy",
            "-af", "loudnorm=I=-14:TP=-1.5:LRA=11",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            final_output,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            # If loudnorm fails, fall back to the raw concat
            logger.warning("Loudnorm failed, using raw concat: %s", result.stderr[-300:])
            import shutil as _shutil
            _shutil.copy2(raw_concat, final_output)

        # Step 3c: Mix in background music (subtle, behind narration)
        video_duration = _get_duration(final_output)
        if BG_MUSIC_ENABLED and video_duration > 0:
            logger.info("Mixing background music into final video ...")
            bg_output = final_output.replace(".mp4", "_bgm.mp4")
            bg_result = _mix_bg_music_into_video(final_output, bg_output, video_duration)
            if bg_result and os.path.exists(bg_result):
                os.replace(bg_result, final_output)

        duration = _get_duration(final_output)
        size_mb = os.path.getsize(final_output) / 1e6
        logger.info(
            "Final video: %s (%.1f min, %.0f MB)",
            final_output, duration / 60, size_mb,
        )
        return final_output

    except Exception as e:
        logger.error("Assembly error: %s", e)
        return None

    finally:
        # Clean up temp files (keep final output)
        import shutil
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass
