"""
tts_engine.py — Text-to-Speech engine for generating narration audio.

Supports multiple backends (in priority order):
  1. Edge TTS  — Microsoft Neural voices, high quality, free (default)
  2. Kokoro TTS API — kokorotts.com, high quality, free tier
  3. gTTS — Google TTS, robotic but reliable last resort

Generates MP3 files with loudness normalization so they're
always clear and punchy when mixed into the video.
"""

import os
import asyncio
import logging
import subprocess
import requests
from pathlib import Path

from pipeline.config import (
    TTS_ENGINE, TTS_LANGUAGE, TTS_SLOW, NARRATION_DIR,
    TTS_VOICE, TTS_KOKORO_VOICE,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Edge TTS  (Microsoft Neural voices — high quality, natural sounding)
# ---------------------------------------------------------------------------

def _generate_edge_tts(text: str, output_path: str, voice: str = TTS_VOICE) -> bool:
    """Generate audio using Microsoft Edge TTS (neural voices)."""
    try:
        import edge_tts

        async def _run():
            communicate = edge_tts.Communicate(text, voice)
            await communicate.save(output_path)

        asyncio.run(_run())
        logger.debug("Edge TTS saved: %s (voice=%s)", output_path, voice)
        return True
    except ImportError:
        logger.warning("edge-tts not installed. Run: pip install edge-tts")
        return False
    except Exception as e:
        logger.warning("Edge TTS failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Kokoro TTS API  (kokorotts.com — high quality, free tier)
# ---------------------------------------------------------------------------

def _generate_kokoro(text: str, output_path: str, voice: str = TTS_KOKORO_VOICE) -> bool:
    """Generate audio using Kokoro TTS API."""
    try:
        response = requests.post(
            "https://api.kokorotts.com/v1/audio/speech",
            json={
                "model": "kokoro",
                "input": text,
                "voice": voice,
                "response_format": "mp3",
                "speed": 1.0,
            },
            timeout=30,
        )
        if response.status_code == 200:
            with open(output_path, "wb") as f:
                f.write(response.content)
            logger.debug("Kokoro TTS saved: %s (voice=%s)", output_path, voice)
            return True
        else:
            logger.warning("Kokoro TTS API error %d: %s", response.status_code, response.text[:200])
            return False
    except Exception as e:
        logger.warning("Kokoro TTS failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# gTTS  (Google Text-to-Speech — robotic but reliable)
# ---------------------------------------------------------------------------

def _generate_gtts(text: str, output_path: str, language: str = TTS_LANGUAGE) -> bool:
    """Generate audio using Google Text-to-Speech (gTTS)."""
    try:
        from gtts import gTTS

        tts = gTTS(text=text, lang=language, slow=TTS_SLOW)
        tts.save(output_path)
        logger.debug("gTTS saved: %s", output_path)
        return True
    except ImportError:
        logger.error("gTTS not installed. Run: pip install gTTS")
        return False
    except Exception as e:
        logger.error("gTTS failed: %s", e)
        return False


# ---------------------------------------------------------------------------
# Audio post-processing
# ---------------------------------------------------------------------------

def _normalize_audio(input_path: str) -> str | None:
    """
    Post-process TTS audio: normalize loudness and boost for clear narration.
    Returns path to the normalised .mp3 file, or None on failure.
    """
    norm_path = input_path.rsplit(".", 1)[0] + "_norm.mp3"
    try:
        cmd = [
            "ffmpeg", "-y",
            "-i", input_path,
            "-af", (
                "loudnorm=I=-14:TP=-2:LRA=7,"
                "volume=1.3,"
                "aresample=44100"
            ),
            "-ac", "2",
            "-c:a", "libmp3lame",
            "-b:a", "192k",
            norm_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and os.path.exists(norm_path):
            # Remove original raw file
            try:
                os.remove(input_path)
            except OSError:
                pass
            logger.debug("Normalised TTS audio: %s", norm_path)
            return norm_path
        else:
            logger.debug("TTS normalisation failed (non-critical): %s", result.stderr[-200:])
            if os.path.exists(norm_path):
                os.remove(norm_path)
            return None
    except Exception as e:
        logger.debug("TTS normalisation error: %s", e)
        if os.path.exists(norm_path):
            os.remove(norm_path)
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def generate_narration_audio(
    text: str,
    clip_id: str,
    engine: str = TTS_ENGINE,
) -> str | None:
    """
    Generate a narration audio file for a given text.

    Priority chain: edge_tts → kokoro → gtts
    After generation, loudness-normalises the output for consistent volume.

    Args:
        text: The narration text to speak.
        clip_id: Unique identifier (used for filename).
        engine: TTS backend ("edge_tts", "kokoro", "gtts", or "auto").

    Returns:
        Path to the generated audio file, or None on failure.
    """
    if not text or not text.strip():
        logger.debug("No text provided for TTS — skipping.")
        return None

    NARRATION_DIR.mkdir(parents=True, exist_ok=True)

    # Check for already-existing normalised or raw versions
    base = str(NARRATION_DIR / f"{clip_id}_narration")
    for ext_check in ("_norm.mp3", ".mp3", ".wav"):
        if os.path.exists(base + ext_check):
            logger.debug("Narration already exists: %s", base + ext_check)
            return base + ext_check

    output_path = base + ".mp3"
    logger.info("  Generating TTS (%s) for clip %s ...", engine, clip_id)

    success = False

    if engine == "edge_tts":
        success = _generate_edge_tts(text, output_path)
        if not success:
            logger.info("  Edge TTS failed, trying Kokoro ...")
            success = _generate_kokoro(text, output_path)
        if not success:
            logger.info("  Kokoro failed, trying gTTS ...")
            success = _generate_gtts(text, output_path)

    elif engine == "kokoro":
        success = _generate_kokoro(text, output_path)
        if not success:
            logger.info("  Kokoro failed, trying Edge TTS ...")
            success = _generate_edge_tts(text, output_path)
        if not success:
            logger.info("  Edge TTS failed, trying gTTS ...")
            success = _generate_gtts(text, output_path)

    elif engine == "gtts":
        success = _generate_gtts(text, output_path)

    else:
        # "auto" — try all in order: edge → kokoro → gtts
        success = _generate_edge_tts(text, output_path)
        if not success:
            success = _generate_kokoro(text, output_path)
        if not success:
            success = _generate_gtts(text, output_path)

    if not success:
        logger.error("All TTS engines failed for clip %s", clip_id)
        return None

    # Post-process: loudness-normalize
    norm_path = _normalize_audio(output_path)
    if norm_path:
        return norm_path

    return output_path


def get_audio_duration(filepath: str) -> float:
    """Get the duration of an audio file in seconds."""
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
            timeout=15,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0
