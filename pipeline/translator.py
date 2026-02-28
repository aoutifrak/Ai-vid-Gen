"""
translator.py — High-quality LLM-powered translation for narration & titles.

Uses g4f (free LLM providers) to translate text from English to the
target LANGUAGE configured in .env.  Much better quality than Google
Translate for natural-sounding narration.

Falls back to deep-translator (Google Translate) if all LLM providers fail.
If LANGUAGE is "en", returns original text unchanged.
"""

import json
import time
import random
import logging
from typing import Optional

from pipeline.config import LANGUAGE

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Language name mapping (for LLM prompts)
# ---------------------------------------------------------------------------
_LANG_NAMES = {
    "ar": "Arabic", "es": "Spanish", "fr": "French", "de": "German",
    "pt": "Portuguese", "it": "Italian", "ru": "Russian", "ja": "Japanese",
    "ko": "Korean", "zh": "Chinese", "hi": "Hindi", "tr": "Turkish",
    "nl": "Dutch", "pl": "Polish", "sv": "Swedish", "id": "Indonesian",
    "th": "Thai", "vi": "Vietnamese", "uk": "Ukrainian", "bn": "Bengali",
    "ms": "Malay", "fil": "Filipino", "ro": "Romanian", "cs": "Czech",
    "el": "Greek", "hu": "Hungarian", "he": "Hebrew", "fa": "Persian",
    "ur": "Urdu", "sw": "Swahili",
}

_TRANSLATE_ENABLED = LANGUAGE and LANGUAGE != "en"
_TARGET_LANG_NAME = _LANG_NAMES.get(LANGUAGE, LANGUAGE)

# ---------------------------------------------------------------------------
# g4f LLM providers (tested & working, no API key needed)
# ---------------------------------------------------------------------------
_g4f_available = False
_PROVIDERS = []

try:
    from g4f.client import Client as G4FClient
    from g4f import Provider

    for name in ("Yqcloud", "PollinationsAI", "Chatai", "WeWordle"):
        prov = getattr(Provider, name, None)
        if prov:
            _PROVIDERS.append(prov)

    if _PROVIDERS:
        _g4f_available = True
        logger.info("🌐 Translator: g4f available with %d providers (target: %s)",
                     len(_PROVIDERS), _TARGET_LANG_NAME)
except ImportError:
    logger.debug("g4f not installed — will use deep-translator fallback")

# ---------------------------------------------------------------------------
# deep-translator fallback
# ---------------------------------------------------------------------------
_deep_translator = None


def _get_deep_translator():
    """Lazy-init deep-translator as fallback."""
    global _deep_translator
    if _deep_translator is None:
        try:
            from deep_translator import GoogleTranslator
            _deep_translator = GoogleTranslator(source="en", target=LANGUAGE)
        except Exception:
            pass
    return _deep_translator


# ---------------------------------------------------------------------------
# Translation cache (in-memory)
# ---------------------------------------------------------------------------
_cache: dict[str, str] = {}


def _llm_translate(text: str) -> Optional[str]:
    """
    Translate text using g4f LLM providers.
    Returns translated text or None on failure.
    """
    if not _g4f_available or not _PROVIDERS:
        return None

    prompt = (
        f"You are a professional translator. Translate the following English text "
        f"to {_TARGET_LANG_NAME}. The translation must be natural, fluent, and "
        f"suitable for spoken narration in a video.\n\n"
        f"Rules:\n"
        f"- Return ONLY the translated text, nothing else\n"
        f"- No explanations, no quotes, no markdown\n"
        f"- Keep numbers as-is (e.g. '5' stays '5')\n"
        f"- Make it sound natural for a native {_TARGET_LANG_NAME} speaker\n"
        f"- If the text is a video title, make it catchy and engaging\n\n"
        f"English text: {text}"
    )

    for attempt in range(len(_PROVIDERS) * 2):
        provider = _PROVIDERS[attempt % len(_PROVIDERS)]
        prov_name = getattr(provider, "__name__", str(provider))

        try:
            client = G4FClient(provider=provider)
            resp = client.chat.completions.create(
                model="",
                messages=[{"role": "user", "content": prompt}],
            )
            content = resp.choices[0].message.content
            if content:
                result = content.strip().strip('"').strip("'").strip("`")
                # Basic sanity: result shouldn't be English back or empty
                if result and len(result) > 1 and result.lower() != text.lower():
                    logger.debug("Translated via %s: '%s' → '%s'",
                                 prov_name, text[:40], result[:40])
                    return result
        except Exception as e:
            logger.debug("Translation provider %s failed: %s", prov_name, str(e)[:60])

        delay = min(10, 1.5 ** attempt + random.uniform(0, 0.5))
        time.sleep(delay)

    return None


def _deep_translate(text: str) -> Optional[str]:
    """Fallback: translate via deep-translator (Google Translate)."""
    translator = _get_deep_translator()
    if translator is None:
        return None
    try:
        result = translator.translate(text)
        if result and len(result.strip()) > 0:
            return result.strip()
    except Exception as e:
        logger.debug("deep-translator failed: %s", e)
    return None


# ---------------------------------------------------------------------------
# Batch translation (efficient for multiple titles)
# ---------------------------------------------------------------------------

def _llm_translate_batch(texts: list[str]) -> Optional[list[str]]:
    """
    Translate multiple texts at once using LLM.
    Returns list of translated strings or None on failure.
    """
    if not _g4f_available or not _PROVIDERS or not texts:
        return None

    numbered = "\n".join(f"{i+1}. {t}" for i, t in enumerate(texts))
    prompt = (
        f"You are a professional translator. Translate ALL of the following "
        f"English texts to {_TARGET_LANG_NAME}.\n\n"
        f"Rules:\n"
        f"- Return a JSON array of translated strings in the SAME order\n"
        f"- Each translation must be natural and fluent for native speakers\n"
        f"- Keep numbers as-is\n"
        f"- No explanations, ONLY the JSON array\n"
        f"- Make video titles catchy and engaging in {_TARGET_LANG_NAME}\n\n"
        f"Texts to translate:\n{numbered}"
    )

    for attempt in range(len(_PROVIDERS) * 2):
        provider = _PROVIDERS[attempt % len(_PROVIDERS)]
        prov_name = getattr(provider, "__name__", str(provider))

        try:
            client = G4FClient(provider=provider)
            resp = client.chat.completions.create(
                model="",
                messages=[{"role": "user", "content": prompt}],
            )
            content = resp.choices[0].message.content
            if content:
                content = content.strip()
                start = content.find("[")
                end = content.rfind("]") + 1
                if start >= 0 and end > start:
                    parsed = json.loads(content[start:end])
                    if isinstance(parsed, list) and len(parsed) == len(texts):
                        logger.info("Batch translated %d texts via %s",
                                    len(texts), prov_name)
                        return parsed
        except Exception as e:
            logger.debug("Batch translation via %s failed: %s",
                         prov_name, str(e)[:60])

        delay = min(10, 1.5 ** attempt + random.uniform(0, 0.5))
        time.sleep(delay)

    return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def translate_text(text: str) -> str:
    """
    Translate text from English to the configured LANGUAGE using LLM.
    Falls back to Google Translate if LLM fails.

    Returns original text if LANGUAGE is 'en' or all translation fails.
    """
    if not text or not text.strip():
        return text
    if not _TRANSLATE_ENABLED:
        return text

    # Check cache
    if text in _cache:
        return _cache[text]

    # Try LLM first (much better quality)
    result = _llm_translate(text)

    # Fallback to deep-translator
    if not result:
        logger.debug("LLM translation failed, trying deep-translator ...")
        result = _deep_translate(text)

    if result:
        _cache[text] = result
        return result

    return text


def translate_batch(texts: list[str]) -> list[str]:
    """
    Translate a list of texts efficiently (batch LLM call).
    Falls back to individual translation if batch fails.
    """
    if not _TRANSLATE_ENABLED or not texts:
        return texts

    # Check which ones are already cached
    uncached_indices = [i for i, t in enumerate(texts) if t not in _cache and t.strip()]
    if not uncached_indices:
        return [_cache.get(t, t) for t in texts]

    # Try batch translation for uncached texts
    uncached_texts = [texts[i] for i in uncached_indices]
    batch_result = _llm_translate_batch(uncached_texts)

    if batch_result:
        for idx, translated in zip(uncached_indices, batch_result):
            _cache[texts[idx]] = translated
        return [_cache.get(t, t) for t in texts]

    # Fallback: translate individually
    logger.info("Batch translation failed — translating individually ...")
    results = []
    for t in texts:
        results.append(translate_text(t))
        time.sleep(0.5)  # Be polite
    return results


def translate_numbered_narration(idx: int, title: str) -> str:
    """
    Build the numbered narration text, translated to target language.

    English: "Number 1. Some Reddit title here"
    Arabic:  "رقم 1. <translated title>"
    """
    if not _TRANSLATE_ENABLED:
        return f"Number {idx}. {title}"

    # Translate the full narration as one piece for natural flow
    full_text = f"Number {idx}. {title}"
    return translate_text(full_text)


def translate_intro(headline: str) -> str:
    """Translate the intro headline for TTS."""
    return translate_text(headline)


def translate_outro() -> str:
    """Return the outro text in the target language."""
    outro_en = "That's all for today. See you in the next one."
    return translate_text(outro_en)


def is_translation_enabled() -> bool:
    """Check if translation is active (LANGUAGE != 'en')."""
    return _TRANSLATE_ENABLED
