"""
elevenlabs_narrator.py — Generate narration audio via ElevenLabs TTS API.

Uses the ElevenLabs REST API to generate high-quality narration audio:
  - Supports Arabic and 28+ languages via eleven_multilingual_v2
  - No browser automation needed — pure API calls
  - Concatenates per-scene narrations with silence gaps

The overlay_narration_on_clip function from tts_narrator is reused
for the final ffmpeg mixing step.
"""

import os
import time
import logging
import subprocess
from pathlib import Path
from typing import Optional

try:
    import requests
except ImportError:
    raise ImportError("requests is required: pip install requests")

logger = logging.getLogger(__name__)

# ── Defaults ─────────────────────────────────────────────────────────
DEFAULT_MODEL = "eleven_multilingual_v2"
DEFAULT_VOICE_ID = "onwK4e9ZLuTAKqWW03F9"  # Daniel — deep male narrative voice
DEFAULT_OUTPUT_FORMAT = "mp3_44100_128"
API_BASE = "https://api.elevenlabs.io/v1"


# ── Voice presets (name → voice_id) ──────────────────────────────────
VOICE_PRESETS = {
    # Male voices
    "daniel": "onwK4e9ZLuTAKqWW03F9",       # Deep, authoritative narrator
    "adam": "pNInz6obpgDQGcFmaJgB",          # Deep, middle-aged American
    "antoni": "ErXwobaYiN019PkySvjV",        # Well-rounded, warm
    "arnold": "VR6AewLTigWG4xSOukaG",        # Crisp American
    "clyde": "2EiwWnXFnvU5JabPnv8n",         # War veteran character
    "dave": "CYw3kZ02Hs0563khs1Fj",          # British conversational
    "fin": "D38z5RcWu1voky8WS1ja",           # Irish male
    "harry": "SOYHLrjzK2X1ezoPC6cr",         # American, young
    "josh": "TxGEqnHWrfWFTfGW9XjX",         # Deep, young American

    # Female voices
    "rachel": "21m00Tcm4TlvDq8ikWAM",        # Calm, young American
    "domi": "AZnzlk1XvdvUeBnXmlld",          # Strong, young American
    "elli": "MF3mGyEYCl7XYWbV9V6O",          # Young American
    "bella": "EXAVITQu4vr4xnSDxMaL",         # Soft American
    "charlotte": "XB0fDUnXU5powFXDhCwa",      # Seductive Swedish
    "dorothy": "ThT5KcBeYPX3keUQqHPh",        # British pleasant
    "sarah": "EXAVITQu4vr4xnSDxMaL",         # Soft, young American
}


def _get_api_key() -> str:
    """Get ElevenLabs API key from environment."""
    key = os.environ.get("ELEVENLABS_API_KEY", "")
    if not key:
        # Try loading from .env file
        env_path = Path(__file__).resolve().parent.parent / ".env"
        if env_path.exists():
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("ELEVENLABS_API_KEY="):
                        key = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
    if not key:
        raise RuntimeError(
            "ELEVENLABS_API_KEY not set. Add it to .env or export it."
        )
    return key


def _resolve_voice_id(voice: str) -> str:
    """Resolve a voice name or ID to a voice_id.

    Accepts either:
      - A preset name (e.g. 'daniel', 'rachel')
      - A raw ElevenLabs voice_id string
    """
    if not voice:
        return DEFAULT_VOICE_ID

    lower = voice.lower().strip()
    if lower in VOICE_PRESETS:
        return VOICE_PRESETS[lower]

    # Assume it's a raw voice ID if it's long enough
    if len(voice) >= 15:
        return voice

    logger.warning("Unknown voice '%s' — using default (Daniel)", voice)
    return DEFAULT_VOICE_ID


def generate_narration(
    text: str,
    output_path: str | Path,
    voice: str = "",
    model_id: str = DEFAULT_MODEL,
    language_code: str = "",
    stability: float = 0.5,
    similarity_boost: float = 0.75,
    style: float = 0.0,
    speed: float = 1.0,
) -> Optional[Path]:
    """
    Generate TTS audio via ElevenLabs API.

    Args:
        text: The narration text.
        output_path: Where to save the audio (.mp3).
        voice: Voice name preset or ElevenLabs voice_id.
        model_id: ElevenLabs model (default: eleven_multilingual_v2).
        language_code: ISO 639-1 code (e.g. 'ar' for Arabic, 'en' for English).
        stability: Voice stability (0-1). Lower = more expressive.
        similarity_boost: Similarity boost (0-1). Higher = closer to original voice.
        style: Style exaggeration (0-1). Higher = more stylized.
        speed: Speech speed multiplier (0.5-2.0).

    Returns:
        Path to saved audio file, or None on failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not text or not text.strip():
        logger.warning("Empty narration text — skipping")
        return None

    api_key = _get_api_key()
    voice_id = _resolve_voice_id(voice)

    url = f"{API_BASE}/text-to-speech/{voice_id}"
    headers = {
        "xi-api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "audio/mpeg",
    }

    payload = {
        "text": text.strip(),
        "model_id": model_id,
        "voice_settings": {
            "stability": stability,
            "similarity_boost": similarity_boost,
            "style": style,
            "use_speaker_boost": True,
            "speed": speed,
        },
    }

    # Add language code if specified (helps with Arabic, etc.)
    if language_code:
        payload["language_code"] = language_code

    params = {
        "output_format": DEFAULT_OUTPUT_FORMAT,
    }

    logger.info(
        "ElevenLabs TTS: voice=%s model=%s lang=%s text='%s...' (%d chars)",
        voice_id[:12], model_id, language_code or "auto",
        text[:60], len(text),
    )

    try:
        response = requests.post(
            url,
            json=payload,
            headers=headers,
            params=params,
            timeout=120,
        )

        if response.status_code == 200:
            with open(output_path, "wb") as f:
                f.write(response.content)

            size_kb = output_path.stat().st_size / 1024
            logger.info(
                "✅ Narration saved: %s (%.1f KB)",
                output_path.name, size_kb,
            )
            return output_path

        elif response.status_code == 401:
            logger.error("ElevenLabs API: Unauthorized — check your API key")
            return None
        elif response.status_code == 422:
            error_detail = response.json() if response.text else {}
            logger.error("ElevenLabs API: Validation error — %s", error_detail)
            return None
        elif response.status_code == 429:
            logger.warning("ElevenLabs API: Rate limited — waiting 30s")
            time.sleep(30)
            # Retry once
            response = requests.post(
                url, json=payload, headers=headers, params=params, timeout=120,
            )
            if response.status_code == 200:
                with open(output_path, "wb") as f:
                    f.write(response.content)
                logger.info("✅ Narration saved (after retry): %s", output_path.name)
                return output_path
            logger.error("ElevenLabs API: Still rate limited after retry")
            return None
        else:
            logger.error(
                "ElevenLabs API error %d: %s",
                response.status_code, response.text[:300],
            )
            return None

    except requests.exceptions.Timeout:
        logger.error("ElevenLabs API timeout for text: '%s...'", text[:50])
        return None
    except requests.exceptions.ConnectionError as e:
        logger.error("ElevenLabs API connection error: %s", e)
        return None
    except Exception as e:
        logger.exception("ElevenLabs TTS failed: %s", e)
        return None


def generate_all_narrations(
    scene_narrations: list[tuple[int, str]],
    output_dir: str | Path,
    voice: str = "",
    model_id: str = DEFAULT_MODEL,
    language_code: str = "",
    stability: float = 0.5,
    similarity_boost: float = 0.75,
    style: float = 0.0,
    speed: float = 1.0,
) -> list[Path]:
    """
    Generate narration audio for all scenes via ElevenLabs API.

    Args:
        scene_narrations: List of (scene_id, narration_text) tuples.
        output_dir: Directory to save audio files.
        voice: Voice name or ID.
        model_id: ElevenLabs model to use.
        language_code: ISO 639-1 language code.
        stability: Voice stability.
        similarity_boost: Similarity boost.
        style: Style exaggeration.
        speed: Speech speed.

    Returns:
        List of Paths to generated audio files (in order).
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    audio_files = []
    total = len(scene_narrations)

    for idx, (scene_id, text) in enumerate(scene_narrations, 1):
        logger.info(
            "🎙 Narration %d/%d — Scene %d (%d chars)",
            idx, total, scene_id, len(text),
        )

        out_path = output_dir / f"scene_{scene_id:03d}_narration.mp3"

        result = generate_narration(
            text=text,
            output_path=out_path,
            voice=voice,
            model_id=model_id,
            language_code=language_code,
            stability=stability,
            similarity_boost=similarity_boost,
            style=style,
            speed=speed,
        )

        if result:
            audio_files.append(result)
        else:
            logger.warning("Failed to generate narration for scene %d", scene_id)

        # Small delay between API calls to avoid rate limiting
        if idx < total:
            time.sleep(1.0)

    logger.info(
        "Narration complete: %d/%d scenes generated",
        len(audio_files), total,
    )
    return audio_files


def concatenate_audio_files(
    audio_files: list[Path],
    output_path: str | Path,
    gap_seconds: float = 0.3,
) -> Optional[Path]:
    """
    Concatenate multiple audio files with silence gaps between them.

    Uses ffmpeg to:
      1. Create silence segments between narrations
      2. Concatenate all audio + silence into one track

    Args:
        audio_files: Ordered list of audio file paths.
        output_path: Where to save the concatenated audio.
        gap_seconds: Silence duration between segments (seconds).

    Returns:
        Path to concatenated file, or None on failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not audio_files:
        logger.warning("No audio files to concatenate")
        return None

    if len(audio_files) == 1:
        # Single file — just copy it
        import shutil
        shutil.copy2(audio_files[0], output_path)
        logger.info("Single narration file copied to %s", output_path.name)
        return output_path

    # Build ffmpeg filter for concatenation with silence gaps
    inputs = []
    filter_parts = []

    for i, audio_file in enumerate(audio_files):
        if not audio_file.exists():
            logger.warning("Audio file missing: %s — skipping", audio_file)
            continue
        inputs.extend(["-i", str(audio_file)])

        # Label for this input
        filter_parts.append(f"[{i}:a]")

        # Add silence gap after each segment except the last
        if i < len(audio_files) - 1:
            silence_label = f"[silence{i}]"
            filter_parts.append(silence_label)

    if not inputs:
        logger.error("No valid audio files for concatenation")
        return None

    # Build the filter: generate silence + concatenate all
    n_inputs = len(audio_files)
    n_segments = n_inputs + (n_inputs - 1)  # audio + silence gaps

    filter_complex_parts = []
    concat_inputs = []

    for i in range(n_inputs):
        concat_inputs.append(f"[{i}:a]")

        if i < n_inputs - 1:
            # Generate silence segment
            silence_tag = f"[s{i}]"
            filter_complex_parts.append(
                f"anullsrc=r=44100:cl=stereo,atrim=0:{gap_seconds}{silence_tag}"
            )
            concat_inputs.append(silence_tag)

    # Concatenate everything
    filter_str = ";".join(filter_complex_parts) if filter_complex_parts else ""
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

    logger.info("Concatenating %d narrations → %s", n_inputs, output_path.name)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )

        if proc.returncode == 0 and output_path.exists():
            size_kb = output_path.stat().st_size / 1024
            logger.info("✅ Concatenated narration: %s (%.1f KB)", output_path.name, size_kb)
            return output_path
        else:
            logger.error("ffmpeg concat failed (rc=%d): %s", proc.returncode, proc.stderr[-500:])
            return None

    except subprocess.TimeoutExpired:
        logger.error("ffmpeg concat timed out")
        return None
    except Exception as e:
        logger.exception("Audio concatenation error: %s", e)
        return None


def list_available_voices(search: str = "") -> list[dict]:
    """
    List available ElevenLabs voices.

    Args:
        search: Optional search filter.

    Returns:
        List of voice info dicts with keys: voice_id, name, labels, category.
    """
    api_key = _get_api_key()

    url = f"{API_BASE.replace('/v1', '/v2')}/voices"
    headers = {"xi-api-key": api_key}
    params = {"page_size": 50}
    if search:
        params["search"] = search

    try:
        response = requests.get(url, headers=headers, params=params, timeout=30)
        if response.status_code == 200:
            data = response.json()
            voices = []
            for v in data.get("voices", []):
                voices.append({
                    "voice_id": v.get("voice_id", ""),
                    "name": v.get("name", ""),
                    "labels": v.get("labels", {}),
                    "category": v.get("category", ""),
                    "preview_url": v.get("preview_url", ""),
                })
            return voices
        else:
            logger.error("Failed to list voices: %s", response.text[:300])
            return []
    except Exception as e:
        logger.error("Error listing voices: %s", e)
        return []
