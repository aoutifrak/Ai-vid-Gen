"""
tts_narrator.py — Text-to-speech narration for cinematic video pipeline.

Detects the language of each scene's narration text, selects an appropriate
voice and speaker, generates an audio file via edge-tts, and overlays it
onto the corresponding video clip using ffmpeg.

Supports 30+ languages with automatic detection via simple heuristics
(Unicode script ranges) and falls back to English.
"""

import asyncio
import logging
import re
import subprocess
import unicodedata
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ── Language detection via Unicode script analysis ───────────────────

# Map Unicode script names → ISO language codes
_SCRIPT_TO_LANG = {
    "ARABIC": "ar",
    "HEBREW": "he",
    "DEVANAGARI": "hi",
    "BENGALI": "bn",
    "GURMUKHI": "pa",
    "GUJARATI": "gu",
    "TAMIL": "ta",
    "TELUGU": "te",
    "KANNADA": "kn",
    "MALAYALAM": "ml",
    "THAI": "th",
    "LAO": "lo",
    "TIBETAN": "bo",
    "MYANMAR": "my",
    "GEORGIAN": "ka",
    "HANGUL": "ko",
    "ETHIOPIC": "am",
    "KHMER": "km",
    "SINHALA": "si",
    "CJK": "zh",
    "HIRAGANA": "ja",
    "KATAKANA": "ja",
    "CYRILLIC": "ru",
    "GREEK": "el",
}

# Best edge-tts voices per language (male narrator preferred for cinematic)
_LANG_VOICES = {
    "ar": ("ar-EG-ShakirNeural", "Arabic (Egyptian)"),
    "he": ("he-IL-AvriNeural", "Hebrew"),
    "hi": ("hi-IN-MadhurNeural", "Hindi"),
    "bn": ("bn-IN-BashkarNeural", "Bengali"),
    "ta": ("ta-IN-ValluvarNeural", "Tamil"),
    "te": ("te-IN-MohanNeural", "Telugu"),
    "kn": ("kn-IN-GaganNeural", "Kannada"),
    "ml": ("ml-IN-MidhunNeural", "Malayalam"),
    "gu": ("gu-IN-NiranjanNeural", "Gujarati"),
    "pa": ("pa-IN-GurpreetNeural", "Punjabi"),
    "th": ("th-TH-NiwatNeural", "Thai"),
    "ko": ("ko-KR-InJoonNeural", "Korean"),
    "ja": ("ja-JP-KeitaNeural", "Japanese"),
    "zh": ("zh-CN-YunxiNeural", "Chinese"),
    "ru": ("ru-RU-DmitryNeural", "Russian"),
    "el": ("el-GR-NestorasNeural", "Greek"),
    "ka": ("ka-GE-GiorgiNeural", "Georgian"),
    "am": ("am-ET-AmehaNeural", "Amharic"),
    "km": ("km-KH-PisethNeural", "Khmer"),
    "tr": ("tr-TR-AhmetNeural", "Turkish"),
    "fa": ("fa-IR-FaridNeural", "Persian"),
    "ur": ("ur-PK-AsadNeural", "Urdu"),
    "fr": ("fr-FR-HenriNeural", "French"),
    "de": ("de-DE-ConradNeural", "German"),
    "es": ("es-ES-AlvaroNeural", "Spanish"),
    "it": ("it-IT-DiegoNeural", "Italian"),
    "pt": ("pt-BR-AntonioNeural", "Portuguese"),
    "nl": ("nl-NL-MaartenNeural", "Dutch"),
    "pl": ("pl-PL-MarekNeural", "Polish"),
    "sv": ("sv-SE-MattiasNeural", "Swedish"),
    "da": ("da-DK-JeppeNeural", "Danish"),
    "fi": ("fi-FI-HarriNeural", "Finnish"),
    "no": ("nb-NO-FinnNeural", "Norwegian"),
    "en": ("en-US-GuyNeural", "English"),
}

# Default fallback
_DEFAULT_VOICE = "en-US-GuyNeural"
_DEFAULT_LANG = "en"


def detect_language(text: str) -> str:
    """Detect language from text using Unicode script analysis.
    
    Counts characters per script, returns the dominant language.
    Falls back to 'en' for Latin script or if detection fails.
    """
    if not text or not text.strip():
        return _DEFAULT_LANG

    script_counts: dict[str, int] = {}
    for ch in text:
        if ch.isspace() or ch in '.,!?;:"\'-()[]{}…،؟؛':
            continue
        try:
            name = unicodedata.name(ch, "")
        except ValueError:
            continue
        if not name:
            continue
        # Extract script from Unicode name (e.g., "ARABIC LETTER BEH" → "ARABIC")
        parts = name.split()
        script = parts[0] if parts else ""
        # Merge CJK variants
        if "CJK" in name:
            script = "CJK"
        script_counts[script] = script_counts.get(script, 0) + 1

    if not script_counts:
        return _DEFAULT_LANG

    # Find dominant script (excluding LATIN — that's the fallback)
    dominant = max(script_counts, key=script_counts.get)

    if dominant == "LATIN":
        # Try to detect Latin-script languages by common words
        lower = text.lower()
        if any(w in lower for w in ["the", "and", "is", "was", "you", "that"]):
            return "en"
        if any(w in lower for w in ["le", "la", "les", "des", "est", "une"]):
            return "fr"
        if any(w in lower for w in ["der", "die", "das", "und", "ist", "ein"]):
            return "de"
        if any(w in lower for w in ["el", "la", "los", "las", "es", "una"]):
            return "es"
        if any(w in lower for w in ["il", "la", "gli", "che", "una", "non"]):
            return "it"
        if any(w in lower for w in ["o", "os", "as", "um", "uma", "não"]):
            return "pt"
        if any(w in lower for w in ["de", "het", "een", "van", "zijn"]):
            return "nl"
        if any(w in lower for w in ["och", "att", "det", "som", "för"]):
            return "sv"
        if any(w in lower for w in ["ve", "bir", "bu", "için", "olan"]):
            return "tr"
        if any(w in lower for w in ["i", "og", "er", "det", "på"]):
            return "no"
        return "en"

    lang = _SCRIPT_TO_LANG.get(dominant, _DEFAULT_LANG)
    return lang


def get_voice_for_language(lang: str) -> tuple[str, str]:
    """Return (voice_id, description) for the given language code."""
    if lang in _LANG_VOICES:
        return _LANG_VOICES[lang]
    return (_DEFAULT_VOICE, "English (fallback)")


async def _generate_tts_async(
    text: str, voice: str, output_path: Path, rate: str = "+0%", pitch: str = "+0Hz"
) -> bool:
    """Generate TTS audio using edge-tts (async)."""
    try:
        import edge_tts
        communicate = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
        await communicate.save(str(output_path))
        return output_path.exists() and output_path.stat().st_size > 0
    except Exception as e:
        logger.error("edge-tts generation failed: %s", e)
        return False


def generate_narration(
    text: str,
    output_path: str | Path,
    lang: Optional[str] = None,
    voice_override: Optional[str] = None,
    rate: str = "-5%",
    pitch: str = "-2Hz",
) -> Optional[Path]:
    """Generate TTS narration audio for a scene.
    
    Auto-detects language if not specified, picks the right voice,
    and generates an MP3 audio file.
    
    Args:
        text: The narration text.
        output_path: Where to save the audio file (.mp3).
        lang: Force a language code (auto-detect if None).
        voice_override: Force a specific edge-tts voice ID (e.g. 'ar-EG-ShakirNeural').
                       Takes priority over lang and auto-detection.
        rate: Speech rate adjustment (e.g. "-10%", "+5%").
        pitch: Pitch adjustment (e.g. "-2Hz", "+3Hz").
        
    Returns:
        Path to the generated audio file, or None on failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not text or not text.strip():
        logger.warning("Empty narration text — skipping TTS")
        return None

    # Pick voice: explicit override > language lookup > auto-detect
    if voice_override:
        voice = voice_override
        voice_desc = f"override ({voice_override})"
    else:
        detected_lang = lang or detect_language(text)
        voice, voice_desc = get_voice_for_language(detected_lang)

    logger.info(
        "TTS: voice=%s (%s) — %s",
        voice, voice_desc, text[:60],
    )

    # Run async TTS
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            # If already in an async context, create a new loop
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor() as pool:
                ok = pool.submit(
                    lambda: asyncio.run(_generate_tts_async(text, voice, output_path, rate, pitch))
                ).result(timeout=60)
        else:
            ok = loop.run_until_complete(
                _generate_tts_async(text, voice, output_path, rate, pitch)
            )
    except RuntimeError:
        ok = asyncio.run(_generate_tts_async(text, voice, output_path, rate, pitch))

    if ok:
        logger.info("TTS audio saved: %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024)
        return output_path
    else:
        logger.error("TTS generation failed for: %s", text[:60])
        return None


def overlay_narration_on_clip(
    video_path: str | Path,
    narration_path: str | Path,
    output_path: Optional[str | Path] = None,
    narration_volume: float = 1.5,
    original_volume: float = 0.15,
    timeout: int = 120,
) -> Optional[Path]:
    """Overlay narration audio onto a video clip using ffmpeg.
    
    If the video already has audio (e.g., Grok bg music), it mixes
    the original audio (lowered) with the narration on top.
    If the video has no audio, narration becomes the only audio track.
    
    The narration is padded/trimmed to match the video length so
    the video is never truncated.
    
    Args:
        video_path: Input video clip.
        narration_path: TTS narration audio (.mp3).
        output_path: Where to save the result. If None, replaces the original.
        narration_volume: Volume for narration (default 1.5 = loud).
        original_volume: Volume for original video audio (default 0.15 = quiet bg).
        timeout: Timeout for ffmpeg command in seconds (default 120).
        
    Returns:
        Path to the output video, or None on failure.
    """
    video_path = Path(video_path)
    narration_path = Path(narration_path)

    if not video_path.exists():
        logger.error("Video not found: %s", video_path)
        return None
    if not narration_path.exists():
        logger.error("Narration audio not found: %s", narration_path)
        return None

    # Get video duration first
    vid_duration = _get_duration(video_path)
    if vid_duration <= 0:
        logger.error("Cannot determine video duration: %s", video_path)
        return None

    original_size = video_path.stat().st_size

    if output_path is None:
        output_path = video_path.with_suffix(".narrated.mp4")
        replace_original = True
    else:
        output_path = Path(output_path)
        replace_original = False

    output_path.parent.mkdir(parents=True, exist_ok=True)

    has_audio = _video_has_audio(video_path)

    if has_audio:
        # Mix: lower original audio + loud narration overlay
        # apad pads narration with silence to match video length
        # Use duration=longest so the full video plays
        filter_complex = (
            f"[0:a]volume={original_volume}[orig];"
            f"[1:a]volume={narration_volume},apad=whole_dur={vid_duration}[narr];"
            f"[orig][narr]amix=inputs=2:duration=first:dropout_transition=2[aout]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-i", str(narration_path),
            "-filter_complex", filter_complex,
            "-map", "0:v:0",
            "-map", "[aout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-t", str(vid_duration),
            "-movflags", "+faststart",
            str(output_path),
        ]
    else:
        # No original audio — narration is the only audio track
        # apad pads narration with silence to fill video length
        filter_complex = (
            f"[1:a]volume={narration_volume},apad=whole_dur={vid_duration}[aout]"
        )
        cmd = [
            "ffmpeg", "-y",
            "-i", str(video_path),
            "-i", str(narration_path),
            "-filter_complex", filter_complex,
            "-map", "0:v:0",
            "-map", "[aout]",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
            "-c:a", "aac", "-b:a", "192k",
            "-t", str(vid_duration),
            "-movflags", "+faststart",
            str(output_path),
        ]

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0:
            logger.error("ffmpeg narration overlay failed: %s", result.stderr[-500:])
            return None
    except subprocess.TimeoutExpired:
        logger.error("ffmpeg narration overlay timed out")
        return None

    # Validate output — must exist, be non-empty, and not drastically smaller
    if not output_path.exists() or output_path.stat().st_size == 0:
        logger.error("Narration overlay produced empty file")
        return None

    out_size = output_path.stat().st_size
    if out_size < original_size * 0.3:
        logger.error(
            "Narration overlay produced suspicious file (%.1f KB vs %.1f KB original) — keeping original",
            out_size / 1024, original_size / 1024,
        )
        try:
            output_path.unlink()
        except Exception:
            pass
        return None

    # Replace original if needed
    if replace_original:
        try:
            video_path.unlink()
            output_path.rename(video_path)
            output_path = video_path
        except Exception as e:
            logger.warning("Could not replace original: %s", e)

    logger.info("Narration overlaid: %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024)
    return output_path


def _get_duration(media_path: Path) -> float:
    """Get duration of a media file in seconds."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "csv=p=0",
        str(media_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def _video_has_audio(video_path: Path) -> bool:
    """Check if a video file has an audio stream."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0",
        str(video_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return "audio" in result.stdout.lower()
    except Exception:
        return False
