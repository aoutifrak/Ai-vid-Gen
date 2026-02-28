"""
ai_headline.py — AI-powered headline & hashtag generator for video uploads.

Uses free LLM providers (g4f → WeWordle / Groq) to generate catchy
YouTube/TikTok headlines with relevant hashtags from the video content.

No API key required — uses the same approach as the CPA-Video project.
"""

import json
import time
import random
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# g4f-based LLM generation (same providers as CPA-Video llm_client.py)
# ---------------------------------------------------------------------------

_g4f_available = False
_g4f_client = None

try:
    import g4f
    from g4f.client import Client as G4FClient
    from g4f import Provider

    # Try multiple providers in order of reliability
    _PROVIDERS = []
    for name in ("WeWordle", "Groq", "PollinationsAI"):
        prov = getattr(Provider, name, None)
        if prov:
            _PROVIDERS.append(prov)

    if _PROVIDERS:
        _g4f_available = True
        logger.info("AI headline: g4f available with %d providers", len(_PROVIDERS))
except ImportError:
    logger.warning("g4f not installed — AI headlines will use template fallback")


def _ask_llm(prompt: str, max_retries: int = 6) -> Optional[str]:
    """
    Send a prompt to a free LLM and return the response text.
    Tries multiple g4f providers with exponential backoff.
    """
    if not _g4f_available:
        return None

    for attempt in range(max_retries):
        provider = _PROVIDERS[attempt % len(_PROVIDERS)]
        prov_name = getattr(provider, "__name__", str(provider))

        try:
            client = G4FClient(provider=provider)
            resp = client.chat.completions.create(
                model="",
                messages=[{"role": "user", "content": prompt}],
            )
            content = resp.choices[0].message.content
            if content and len(content.strip()) > 10:
                logger.info("AI headline generated via %s", prov_name)
                return content.strip()
            logger.debug("Empty response from %s", prov_name)
        except Exception as e:
            logger.debug("Provider %s failed: %s", prov_name, str(e)[:80])

        delay = min(30, 2 ** attempt + random.uniform(0, 1))
        time.sleep(delay)

    return None


# ---------------------------------------------------------------------------
# Headline + hashtag generation
# ---------------------------------------------------------------------------

_HEADLINE_PROMPT = """You are an expert YouTube/TikTok content creator.
I will give you the headline/theme of a compilation video along with the titles of the clips inside.

Generate a catchy, viral-worthy video title (max 80 characters) that:
- Is attention-grabbing and curiosity-inducing
- Uses power words (Insane, Unbelievable, Epic, etc.)
- Is suitable for YouTube Shorts / TikTok
- NEVER mentions Reddit, subreddit, r/, upvote, or any Reddit terminology

Also generate 8-12 relevant hashtags for the video (mix of popular and niche).
IMPORTANT: Do NOT include any Reddit-related hashtags (#reddit, #subreddit, #askreddit, etc.)

Return ONLY valid JSON in this exact format (no other text):
{{"title": "Your Catchy Title Here", "hashtags": ["#funny", "#viral", "#compilation", "#trending"]}}

VIDEO THEME: {headline}
CLIP TITLES:
{clip_titles}
"""

_FALLBACK_HASHTAGS = [
    "#funny", "#viral", "#compilation", "#fyp",
    "#memes", "#trending", "#epic", "#fail", "#lol",
    "#entertainment", "#mustwatch", "#moments",
]


# Reddit keywords to strip from titles and hashtags
_REDDIT_WORDS = [
    "reddit", "subreddit", "r/", "askreddit", "upvote", "downvote",
    "redditor", "redditors", "sub reddit", "aita", "tifu", "eli5",
    "tldr", "tl;dr", "op said", "original poster",
]

_REDDIT_HASHTAG_WORDS = [
    "reddit", "subreddit", "askreddit", "redditor", "upvote",
    "downvote", "aita", "tifu", "eli5",
]


def _strip_reddit_keywords(text: str) -> str:
    """Remove Reddit-specific words/phrases from a title."""
    import re
    result = text
    for word in _REDDIT_WORDS:
        # Case-insensitive replacement
        pattern = re.compile(re.escape(word), re.IGNORECASE)
        result = pattern.sub("", result)
    # Also strip r/SubredditName patterns
    result = re.sub(r'\br/\w+', '', result, flags=re.IGNORECASE)
    # Clean up extra whitespace / dashes left behind
    result = re.sub(r'\s{2,}', ' ', result).strip()
    result = re.sub(r'^[\s\-–—:,]+|[\s\-–—:,]+$', '', result).strip()
    return result


def _is_reddit_hashtag(tag: str) -> bool:
    """Check if a hashtag is Reddit-related."""
    tag_lower = tag.lower().lstrip("#")
    return any(rw in tag_lower for rw in _REDDIT_HASHTAG_WORDS)


def generate_ai_headline(
    headline: str,
    clip_titles: list[str],
) -> tuple[str, list[str]]:
    """
    Generate a catchy headline and hashtags using AI.

    Args:
        headline: The template-based headline (used as theme/context)
        clip_titles: List of Reddit post titles in the compilation

    Returns:
        (ai_title, hashtags) — the AI-generated title string and a list
        of hashtag strings.  Falls back to the original headline +
        default hashtags if AI fails.
    """
    # Build the prompt
    titles_text = "\n".join(f"- {t}" for t in clip_titles[:15])  # Limit to 15
    prompt = _HEADLINE_PROMPT.format(headline=headline, clip_titles=titles_text)

    response = _ask_llm(prompt)

    if response:
        # Try to parse JSON from the response
        try:
            # Clean up: find JSON in the response
            start = response.find("{")
            end = response.rfind("}") + 1
            if start >= 0 and end > start:
                data = json.loads(response[start:end])
                ai_title = data.get("title", "").strip()
                hashtags = data.get("hashtags", [])

                if ai_title and len(ai_title) > 10:
                    # Strip Reddit keywords from title
                    ai_title = _strip_reddit_keywords(ai_title)

                    # Ensure hashtags start with # and filter Reddit ones
                    clean_tags = []
                    for tag in hashtags:
                        tag = tag.strip()
                        if not tag.startswith("#"):
                            tag = f"#{tag}"
                        tag = tag.replace(" ", "")
                        # Skip Reddit-related hashtags
                        if not _is_reddit_hashtag(tag):
                            clean_tags.append(tag)
                    if not clean_tags:
                        clean_tags = _FALLBACK_HASHTAGS[:8]

                    logger.info("✨ AI headline: %s", ai_title)
                    logger.info("   Hashtags: %s", " ".join(clean_tags[:12]))
                    return ai_title, clean_tags[:12]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            logger.warning("Failed to parse AI response: %s", e)

    # Fallback: use the template headline + default hashtags
    logger.info("Using template headline (AI unavailable)")
    clean_headline = _strip_reddit_keywords(headline)
    if len(clean_headline) < 10:
        clean_headline = headline  # Don't destroy it if stripping removed too much
    return clean_headline, _FALLBACK_HASHTAGS[:8]


def build_upload_description(
    headline: str,
    hashtags: list[str],
    clip_titles: list[str] | None = None,
) -> str:
    """
    Build a full YouTube/TikTok description with headline, clip list,
    and hashtags.
    """
    parts = [headline, ""]

    if clip_titles:
        parts.append("Clips in this video:")
        for i, title in enumerate(clip_titles, 1):
            parts.append(f"{i}. {title}")
        parts.append("")

    parts.append(" ".join(hashtags))
    return "\n".join(parts)
