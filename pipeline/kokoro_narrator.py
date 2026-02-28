"""
kokoro_narrator.py — TTS narration using Kokoro API with edge-tts fallback.

Primary:  Kokoro TTS API (https://api.kokorotts.com/v1/audio/speech)
Fallback: edge-tts (Microsoft Edge online TTS)

Pattern borrowed from ytchannelsuploader/utils/audio_generator.py:
  - Try Kokoro up to 2 times
  - On failure, fall back to edge-tts (which is free and reliable)
  - Per-scene generation + concatenation via ffmpeg
"""

import asyncio
import logging
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    raise ImportError("requests is required: pip install requests")

try:
    import edge_tts
except ImportError:
    edge_tts = None  # type: ignore

logger = logging.getLogger(__name__)

# ── Kokoro API ───────────────────────────────────────────────────────
KOKORO_API_URL = "https://api.kokorotts.com/v1/audio/speech"
KOKORO_MODEL = "kokoro"
KOKORO_TIMEOUT = 30  # seconds per request
KOKORO_RETRIES = 2

# ── Kokoro voice presets ─────────────────────────────────────────────
KOKORO_VOICES = {
    # American English
    "michael": "am_michael",
    "adam": "am_adam",
    "echo": "am_echo",
    "eric": "am_eric",
    "liam": "am_liam",
    "onyx": "am_onyx",
    "santa": "am_santa",
    # American Female
    "alloy": "af_alloy",
    "aoede": "af_aoede",
    "bella": "af_bella",
    "heart": "af_heart",
    "jessica": "af_jessica",
    "kore": "af_kore",
    "nicole": "af_nicole",
    "nova": "af_nova",
    "river": "af_river",
    "sarah": "af_sarah",
    "sky": "af_sky",
    # British English
    "alice": "bf_alice",
    "lily": "bf_lily",
    "emma": "bf_emma",
    "george": "bm_george",
    "lewis": "bm_lewis",
    "daniel": "bm_daniel",
}

# ── Edge-TTS voice mapping ──────────────────────────────────────────
EDGE_VOICES = {
    "en": "en-US-GuyNeural",
    "ar": "ar-EG-ShakirNeural",
    "fr": "fr-FR-HenriNeural",
    "de": "de-DE-ConradNeural",
    "es": "es-ES-AlvaroNeural",
    "it": "it-IT-DiegoNeural",
    "pt": "pt-BR-AntonioNeural",
    "ru": "ru-RU-DmitryNeural",
    "ja": "ja-JP-KeitaNeural",
    "ko": "ko-KR-InJoonNeural",
    "zh": "zh-CN-YunxiNeural",
    "hi": "hi-IN-MadhurNeural",
    "tr": "tr-TR-AhmetNeural",
    "fa": "fa-IR-FaridNeural",
}

# Fallback edge-tts voice when nothing matches
DEFAULT_EDGE_VOICE = "en-US-GuyNeural"


# ── Helpers ──────────────────────────────────────────────────────────

def _resolve_kokoro_voice(voice: str) -> str:
    """Resolve a friendly name to a Kokoro voice ID.

    Accepts:
      - Friendly name: 'michael', 'daniel', 'bella'
      - Full Kokoro ID: 'am_michael', 'bm_daniel'
    """
    if not voice:
        return "am_michael"

    lower = voice.lower().strip()
    # Already a full kokoro ID (contains underscore)?
    if "_" in lower:
        return lower
    # Lookup friendly name
    return KOKORO_VOICES.get(lower, "am_michael")


def _resolve_edge_voice(voice: str, lang: str = "en") -> str:
    """Pick the best edge-tts voice given a Kokoro voice name or language."""
    # If the voice string already looks like an edge-tts voice ID, use it
    if voice and "-" in voice and "Neural" in voice:
        return voice

    # Map by language
    return EDGE_VOICES.get(lang, DEFAULT_EDGE_VOICE)


# ── Kokoro TTS ───────────────────────────────────────────────────────

def generate_audio_kokoro(
    text: str,
    output_path: Path,
    voice: str = "am_michael",
    speed: float = 1.0,
) -> bool:
    """Generate audio via Kokoro TTS API.

    Returns True on success, False on failure.
    """
    try:
        response = requests.post(
            KOKORO_API_URL,
            json={
                "model": KOKORO_MODEL,
                "input": text.strip(),
                "voice": voice,
                "response_format": "mp3",
                "speed": speed,
            },
            timeout=KOKORO_TIMEOUT,
        )

        if response.status_code == 200 and len(response.content) > 100:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "wb") as f:
                f.write(response.content)
            logger.info(
                "✅ Kokoro TTS: %s (%.1f KB)",
                output_path.name,
                len(response.content) / 1024,
            )
            return True
        else:
            logger.warning(
                "Kokoro API error %d — %s",
                response.status_code,
                response.text[:200] if response.text else "(empty)",
            )
            return False

    except requests.exceptions.ConnectionError as e:
        logger.warning("Kokoro connection error: %s", e)
        return False
    except requests.exceptions.Timeout:
        logger.warning("Kokoro API timed out")
        return False
    except Exception as e:
        logger.warning("Kokoro TTS unexpected error: %s", e)
        return False


# ── Edge-TTS ─────────────────────────────────────────────────────────

async def _edge_tts_async(text: str, voice: str, output_path: Path) -> bool:
    """Generate audio via edge-tts (async)."""
    try:
        import edge_tts as _et
        comm = _et.Communicate(text, voice)
        await comm.save(str(output_path))
        return output_path.exists() and output_path.stat().st_size > 100
    except Exception as e:
        logger.error("edge-tts async error: %s", e)
        return False


def generate_audio_edge(
    text: str,
    output_path: Path,
    voice: str = DEFAULT_EDGE_VOICE,
) -> bool:
    """Generate audio via edge-tts. Returns True on success."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                ok = pool.submit(
                    lambda: asyncio.run(_edge_tts_async(text, voice, output_path))
                ).result(timeout=60)
        else:
            ok = loop.run_until_complete(
                _edge_tts_async(text, voice, output_path)
            )
    except RuntimeError:
        ok = asyncio.run(_edge_tts_async(text, voice, output_path))

    if ok:
        logger.info(
            "✅ edge-tts: %s (%.1f KB)",
            output_path.name,
            output_path.stat().st_size / 1024,
        )
    else:
        logger.error("edge-tts failed for: %s…", text[:60])
    return ok


# ── Unified generator (Kokoro → edge-tts fallback) ──────────────────

def generate_audio(
    text: str,
    output_path: str | Path,
    voice: str = "",
    lang: str = "en",
    speed: float = 1.0,
) -> Optional[Path]:
    """Generate a single narration audio file.

    1. Try Kokoro TTS up to KOKORO_RETRIES times.
    2. On failure, fall back to edge-tts.

    Args:
        text: Narration text.
        output_path: Destination .mp3 path.
        voice: Voice name (friendly or full Kokoro ID).
        lang: Language code for edge-tts fallback.
        speed: Speech speed (Kokoro only, 0.5–2.0).

    Returns:
        Path on success, None on total failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not text or not text.strip():
        logger.warning("Empty narration text — skipping")
        return None

    kokoro_voice = _resolve_kokoro_voice(voice)
    edge_voice = _resolve_edge_voice(voice, lang)

    # ── Try Kokoro ───────────────────────────────────
    for attempt in range(1, KOKORO_RETRIES + 1):
        logger.info(
            "Kokoro TTS attempt %d/%d — voice=%s — '%s…'",
            attempt, KOKORO_RETRIES, kokoro_voice, text[:50],
        )
        if generate_audio_kokoro(text, output_path, voice=kokoro_voice, speed=speed):
            return output_path
        if attempt < KOKORO_RETRIES:
            time.sleep(1)

    # ── Fallback: edge-tts ───────────────────────────
    logger.warning("Kokoro failed — falling back to edge-tts (voice=%s)", edge_voice)
    if generate_audio_edge(text, output_path, voice=edge_voice):
        return output_path

    logger.error("All TTS providers failed for: '%s…'", text[:60])
    return None


# ── Batch generation ─────────────────────────────────────────────────

def generate_all_narrations(
    scene_narrations: list[tuple[int, str]],
    output_dir: str | Path,
    voice: str = "",
    lang: str = "en",
    speed: float = 1.0,
) -> list[Path]:
    """Generate narration audio for every scene.

    Args:
        scene_narrations: [(scene_id, narration_text), …]
        output_dir: Directory to store per-scene .mp3 files.
        voice: Voice name for Kokoro (with edge-tts fallback).
        lang: Language code for edge-tts fallback voice selection.
        speed: Speech speed (Kokoro only).

    Returns:
        Ordered list of Paths to generated audio files.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    audio_files: list[Path] = []
    total = len(scene_narrations)

    for idx, (scene_id, text) in enumerate(scene_narrations, 1):
        logger.info(
            "🎙 Narration %d/%d — Scene %d (%d chars)",
            idx, total, scene_id, len(text),
        )

        out_path = output_dir / f"scene_{scene_id:03d}_narration.mp3"
        result = generate_audio(
            text=text,
            output_path=out_path,
            voice=voice,
            lang=lang,
            speed=speed,
        )

        if result:
            audio_files.append(result)
        else:
            logger.warning("Narration failed for scene %d — skipping", scene_id)

        # Small pause between API calls
        if idx < total:
            time.sleep(0.5)

    logger.info("Narrations complete: %d/%d scenes", len(audio_files), total)
    return audio_files


# ── Concatenation ────────────────────────────────────────────────────

def concatenate_audio_files(
    audio_files: list[Path],
    output_path: str | Path,
    gap_seconds: float = 0.3,
) -> Optional[Path]:
    """Concatenate multiple audio files with silence gaps via ffmpeg.

    Args:
        audio_files: Ordered list of audio paths.
        output_path: Destination for the merged file.
        gap_seconds: Silence between segments.

    Returns:
        Path to concatenated file, or None on failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not audio_files:
        logger.warning("No audio files to concatenate")
        return None

    if len(audio_files) == 1:
        shutil.copy2(audio_files[0], output_path)
        logger.info("Single narration → %s", output_path.name)
        return output_path

    # Build ffmpeg concat filter with silence gaps
    n = len(audio_files)
    n_segments = n + (n - 1)  # audio segments + silence gaps

    inputs: list[str] = []
    filter_parts: list[str] = []
    concat_inputs: list[str] = []

    for i, af in enumerate(audio_files):
        if not af.exists():
            logger.warning("Missing audio file: %s — skipping", af)
            continue
        inputs.extend(["-i", str(af)])
        concat_inputs.append(f"[{i}:a]")

        if i < n - 1:
            s_tag = f"[s{i}]"
            filter_parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{gap_seconds}{s_tag}"
            )
            concat_inputs.append(s_tag)

    if not inputs:
        logger.error("No valid audio files for concatenation")
        return None

    filter_str = ";".join(filter_parts) if filter_parts else ""
    concat_str = "".join(concat_inputs)

    if filter_str:
        filter_str += f";{concat_str}concat=n={n_segments}:v=0:a=1[out]"
    else:
        filter_str = f"{concat_str}concat=n={n_segments}:v=0:a=1[out]"

    cmd = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", filter_str,
        "-map", "[out]",
        "-c:a", "libmp3lame", "-b:a", "128k",
        str(output_path),
    ]

    logger.info("Concatenating %d narrations → %s", n, output_path.name)

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if proc.returncode == 0 and output_path.exists():
            size_kb = output_path.stat().st_size / 1024
            logger.info("✅ Concat: %s (%.1f KB)", output_path.name, size_kb)
            return output_path
        else:
            logger.error(
                "ffmpeg concat failed (rc=%d): %s",
                proc.returncode, proc.stderr[-500:],
            )
            return None
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg concat timed out")
        return None
    except Exception as e:
        logger.exception("Concat error: %s", e)
        return None
