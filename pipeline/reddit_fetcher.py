"""
reddit_fetcher.py — Fetch video posts from Reddit using public JSON endpoints.

No Reddit API key needed.  Uses the public .json suffix on subreddit URLs
with pagination (after= parameter) to walk through posts.

Strategy for nonstop mode:
  - Each run picks ONE subreddit (rotating) and ONE (sort, time_filter)
    combination (also rotating independently).
  - Pagination cursors are persisted in the DB so each run resumes where
    the previous one left off → always fresh clips.
  - When a cursor is exhausted (no more pages), it resets so the next
    pass through that combo starts from the beginning (new posts will
    have appeared by then).

Filters:
  - Must be a video (is_video=True or recognised video domain)
  - Minimum upvote threshold (default 5000)
  - Not NSFW
  - Not removed / deleted
  - Not previously used (checked against the JSON database)
"""

import time
import logging
from typing import Generator

import requests

from pipeline.config import (
    SUBREDDITS,
    MIN_UPVOTES,
    MAX_POSTS_PER_SUBREDDIT,
    REDDIT_SORTS,
    REDDIT_TIME_FILTERS,
    TARGET_DURATION_SECONDS,
    MIN_CLIP_DURATION,
)
from pipeline.db_manager import (
    get_used_post_ids,
    get_next_subreddit,
    get_next_sort_time,
    get_pagination_cursor,
    save_pagination_cursor,
)
from pipeline.gluetun_proxy import (
    get_proxy_session,
    rotate_ua,
    restart_gluetun,
)

logger = logging.getLogger(__name__)

# Session routed through Gluetun VPN proxy with random UA.
# Replaces the old plain _HEADERS / requests.get() approach.
_session: requests.Session | None = None


def _get_session() -> requests.Session:
    """Lazy-init the proxy session (starts Gluetun container if needed)."""
    global _session
    if _session is None:
        _session = get_proxy_session()
    return _session


def _request_with_retry(url: str, **kwargs) -> requests.Response:
    """
    GET *url* through the VPN proxy.  On 403 / 429, rotate the Gluetun
    container to a new VPN IP and retry (up to 3 times).
    """
    global _session
    session = _get_session()
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            rotate_ua(session)  # fresh UA each request
            resp = session.get(url, **kwargs)
            if resp.status_code in (403, 429):
                logger.warning(
                    "Reddit returned %d on attempt %d — rotating VPN IP ...",
                    resp.status_code, attempt + 1,
                )
                restart_gluetun()
                # Rebuild session with the (potentially new) proxy
                _session = get_proxy_session()
                session = _session
                time.sleep(5)
                continue
            return resp
        except requests.RequestException as e:
            last_exc = e
            logger.warning("Request failed (attempt %d): %s", attempt + 1, e)
            time.sleep(5)
    # All retries exhausted — raise or return last response
    if last_exc:
        raise last_exc
    return resp  # type: ignore[possibly-undefined]

# Domains that host embeddable video
_VIDEO_DOMAINS = {
    "v.redd.it",
    "youtube.com",
    "youtu.be",
    "streamable.com",
    "gfycat.com",
    "imgur.com",
    "i.imgur.com",
    "clips.twitch.tv",
}

# When Reddit doesn't report a video's duration, assume this average (seconds)
_DEFAULT_ESTIMATED_DURATION = 25

# Fetch 1.5x the target duration to have a safety buffer
# (some clips will fail to download or be too short)
_DURATION_BUFFER_MULTIPLIER = 1.5


def _is_video_post(post_data: dict) -> bool:
    """Determine whether a Reddit post contains a downloadable video."""
    if post_data.get("is_video"):
        return True
    domain = post_data.get("domain", "")
    if any(vd in domain for vd in _VIDEO_DOMAINS):
        return True
    # Reddit-hosted video in secure_media
    media = post_data.get("secure_media") or post_data.get("media") or {}
    if "reddit_video" in media:
        return True
    return False


def _extract_video_url(post_data: dict) -> str | None:
    """
    Extract the best downloadable video URL from a Reddit post.
    For Reddit-hosted videos, return the full post permalink so yt-dlp
    can extract video+audio correctly (DASH .mpd URLs often fail).
    For external links (YouTube, Streamable, etc.) return the URL directly.
    """
    # Reddit-hosted video — give yt-dlp the post URL, not the DASH manifest
    media = post_data.get("secure_media") or post_data.get("media") or {}
    reddit_video = media.get("reddit_video", {})
    if reddit_video:
        permalink = post_data.get("permalink", "")
        if permalink:
            return f"https://www.reddit.com{permalink}"
        # Fallback: direct URL field
        fallback = reddit_video.get("fallback_url")
        if fallback:
            return fallback

    # External link (YouTube, Streamable, etc.) — yt-dlp handles these
    url = post_data.get("url", "")
    if url:
        return url

    return None


def _get_top_comment(permalink: str) -> str:
    """
    Fetch the top (highest-upvoted) non-bot comment from a post.
    Skips stickied comments (AutoModerator) and very short comments.
    Used as the narration text for the clip.
    """
    url = f"https://old.reddit.com{permalink}.json?limit=10&sort=top"
    try:
        resp = _request_with_retry(url, timeout=15)
        resp.raise_for_status()
        data = resp.json()

        # Reddit returns [post_listing, comments_listing]
        if len(data) < 2:
            return ""
        comments = data[1].get("data", {}).get("children", [])
        for c in comments:
            if c.get("kind") != "t1":
                continue
            cdata = c.get("data", {})

            # Skip stickied / pinned comments (AutoModerator, bots)
            if cdata.get("stickied", False):
                continue
            # Skip bot authors
            author = (cdata.get("author") or "").lower()
            if author in ("automoderator", "[deleted]", "bot", ""):
                continue

            body = cdata.get("body", "")
            # Skip very short or markdown-heavy comments
            if not body or len(body) < 15:
                continue
            if body.startswith("---") or body.startswith("&gt;This is a friendly"):
                continue

            return body.strip()
    except Exception as e:
        logger.debug("Could not fetch top comment for %s: %s", permalink, e)

    return ""


def fetch_subreddit_videos(
    subreddit: str,
    sort: str = "hot",
    time_filter: str = "week",
    max_posts: int = MAX_POSTS_PER_SUBREDDIT,
    remaining_seconds: float = 0,
    start_after: str | None = None,
) -> tuple[list[dict], str | None]:
    """
    Fetch video posts from a single subreddit using public JSON.

    Args:
        sort: Reddit listing sort (hot, top, new, rising).
        time_filter: Time window for "top" sort (day, week, month, year, all).
        remaining_seconds: If > 0, stop collecting once the estimated
            cumulative duration of collected posts reaches this value.
            Set to 0 to disable the duration budget (use max_posts only).
        start_after: Reddit pagination cursor to resume from (persisted
            between runs so we always get fresh content).

    Returns:
        (posts, next_cursor) — list of post dicts, and the Reddit 'after'
        cursor to persist for the next run. None means no more pages.
    """
    used_ids = get_used_post_ids()
    collected = []
    cumulative_duration = 0.0
    after = start_after  # Resume from where we left off
    last_after = after   # Track final cursor to persist

    base_url = f"https://old.reddit.com/r/{subreddit}/{sort}.json"

    for page in range(10):  # Max 10 pages (~250 posts)
        params = {"limit": 25, "raw_json": 1}
        if sort == "top" and time_filter:
            params["t"] = time_filter
        if after:
            params["after"] = after

        try:
            resp = _request_with_retry(base_url, params=params, timeout=20)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.error("Failed to fetch r/%s page %d: %s", subreddit, page, e)
            break

        listing = data.get("data", {})
        children = listing.get("children", [])
        after = listing.get("after")
        if after:
            last_after = after  # Track for persistence

        if not children:
            last_after = None  # Exhausted — reset next time
            break

        for child in children:
            post = child.get("data", {})
            post_id = post.get("id", "")

            # --- Filters ---
            if post_id in used_ids:
                continue
            if post.get("over_18", False):
                continue
            if post.get("removed_by_category"):
                continue
            score = post.get("score", 0) or post.get("ups", 0)
            if score < MIN_UPVOTES:
                continue
            if not _is_video_post(post):
                continue

            video_url = _extract_video_url(post)
            if not video_url:
                continue

            # Get video duration if Reddit provides it
            media = post.get("secure_media") or post.get("media") or {}
            rv = media.get("reddit_video", {})
            duration = rv.get("duration", 0)
            est_duration = duration if duration > 0 else _DEFAULT_ESTIMATED_DURATION

            collected.append(
                {
                    "post_id": post_id,
                    "title": post.get("title", ""),
                    "subreddit": subreddit,
                    "upvotes": score,
                    "video_url": video_url,
                    "fallback_video_url": rv.get("fallback_url", ""),
                    "permalink": post.get("permalink", ""),
                    "duration": duration,
                    "estimated_duration": est_duration,
                    "top_comment": "",  # Fetched lazily later to save requests
                    "thumbnail": post.get("thumbnail", ""),
                    "preview_image": "",
                    "is_nsfw": post.get("over_18", False),
                }
            )
            cumulative_duration += est_duration

            # Stop if we've hit the post count limit
            if len(collected) >= max_posts:
                break
            # Stop if we've collected enough duration for this subreddit's budget
            if remaining_seconds > 0 and cumulative_duration >= remaining_seconds:
                break

        # Check stopping conditions after processing the page
        if len(collected) >= max_posts:
            break
        if not after:
            last_after = None  # Exhausted all pages
            break
        if remaining_seconds > 0 and cumulative_duration >= remaining_seconds:
            break

        # Polite delay between pages
        time.sleep(2)

    logger.info(
        "r/%s [%s/%s]: found %d eligible posts (~%.0fs estimated). cursor=%s",
        subreddit, sort, time_filter or "-", len(collected), cumulative_duration,
        "yes" if last_after else "exhausted",
    )
    return collected, last_after


def fetch_all_videos() -> list[dict]:
    """
    Fetch videos from ONE subreddit per run, rotating through the
    configured list.  Also rotates through (sort, time_filter) combos
    so across many runs all of hot/top/new/rising × week/all/year/month
    are covered.

    Pagination cursors are persisted in the DB — each run resumes where
    the previous one left off for that specific (sub, sort, time) combo.
    When all pages are exhausted, the cursor resets so the next pass
    picks up any new posts.
    """
    target_with_buffer = TARGET_DURATION_SECONDS * _DURATION_BUFFER_MULTIPLIER
    subs = [s.strip() for s in SUBREDDITS if s.strip()]

    # Pick one subreddit for this run (rotating)
    sub = get_next_subreddit(subs)

    # Pick one (sort, time_filter) combo for this run (rotating independently)
    sort, time_filter = get_next_sort_time(REDDIT_SORTS, REDDIT_TIME_FILTERS)

    # Load saved pagination cursor so we pick up where we left off
    saved_cursor = get_pagination_cursor(sub, sort, time_filter)

    logger.info(
        "🎯 This run: r/%s  sort=%s  time=%s  cursor=%s  (rotating across %d subs × %d combos)",
        sub, sort, time_filter or "-",
        saved_cursor[:20] + "..." if saved_cursor else "start",
        len(subs),
        len(REDDIT_SORTS) * len(REDDIT_TIME_FILTERS),
    )

    posts, next_cursor = fetch_subreddit_videos(
        sub,
        sort=sort,
        time_filter=time_filter,
        remaining_seconds=target_with_buffer,
        start_after=saved_cursor,
    )

    # Persist the cursor for the next run
    save_pagination_cursor(sub, sort, time_filter, next_cursor)

    # If we got nothing with the saved cursor (exhausted), retry from the start
    if not posts and saved_cursor:
        logger.info("Cursor exhausted for r/%s %s/%s — retrying from page 1 ...", sub, sort, time_filter)
        save_pagination_cursor(sub, sort, time_filter, None)
        posts, next_cursor = fetch_subreddit_videos(
            sub,
            sort=sort,
            time_filter=time_filter,
            remaining_seconds=target_with_buffer,
            start_after=None,
        )
        save_pagination_cursor(sub, sort, time_filter, next_cursor)

    # If STILL no posts (all used before), try other sort/time combos
    if not posts:
        logger.info("No new posts from r/%s %s/%s — trying other sort combos ...", sub, sort, time_filter)
        all_sorts = list(REDDIT_SORTS)
        all_times = list(REDDIT_TIME_FILTERS)
        tried = {(sort, time_filter)}

        for alt_sort in all_sorts:
            if alt_sort == "top":
                for alt_time in all_times:
                    if (alt_sort, alt_time) in tried:
                        continue
                    tried.add((alt_sort, alt_time))
                    alt_cursor = get_pagination_cursor(sub, alt_sort, alt_time)
                    posts, next_cursor = fetch_subreddit_videos(
                        sub, sort=alt_sort, time_filter=alt_time,
                        remaining_seconds=target_with_buffer,
                        start_after=alt_cursor,
                    )
                    save_pagination_cursor(sub, alt_sort, alt_time, next_cursor)
                    if posts:
                        logger.info("Found %d posts from r/%s %s/%s (fallback combo)", len(posts), sub, alt_sort, alt_time)
                        break
            else:
                if (alt_sort, "") in tried:
                    continue
                tried.add((alt_sort, ""))
                alt_cursor = get_pagination_cursor(sub, alt_sort, "")
                posts, next_cursor = fetch_subreddit_videos(
                    sub, sort=alt_sort, time_filter="",
                    remaining_seconds=target_with_buffer,
                    start_after=alt_cursor,
                )
                save_pagination_cursor(sub, alt_sort, "", next_cursor)
                if posts:
                    logger.info("Found %d posts from r/%s %s (fallback combo)", len(posts), sub, alt_sort)
                    break

    # If STILL nothing, try other subreddits as last resort
    if not posts:
        logger.info("No posts from r/%s at all — trying other subreddits ...", sub)
        for alt_sub in subs:
            if alt_sub == sub:
                continue
            alt_cursor = get_pagination_cursor(alt_sub, sort, time_filter)
            posts, next_cursor = fetch_subreddit_videos(
                alt_sub, sort=sort, time_filter=time_filter,
                remaining_seconds=target_with_buffer,
                start_after=alt_cursor,
            )
            save_pagination_cursor(alt_sub, sort, time_filter, next_cursor)
            if posts:
                logger.info("Found %d posts from r/%s (fallback subreddit)", len(posts), alt_sub)
                break

    total_estimated = sum(
        p.get("estimated_duration", _DEFAULT_ESTIMATED_DURATION) for p in posts
    )

    # Sort by upvotes descending — pick the best content first
    posts.sort(key=lambda p: p.get("upvotes", 0), reverse=True)

    logger.info(
        "Total: %d eligible videos (~%.0fs estimated, target %.0fs) from r/%s [%s/%s].",
        len(posts), total_estimated, TARGET_DURATION_SECONDS, sub, sort, time_filter or "-",
    )
    return posts


def enrich_top_comments(posts: list[dict]) -> list[dict]:
    """
    Fetch the top comment for each post (used as narration text).
    Done separately to avoid hammering Reddit during the initial fetch.
    """
    for i, post in enumerate(posts):
        if post.get("top_comment"):
            continue
        permalink = post.get("permalink", "")
        if not permalink:
            continue
        logger.debug("Fetching top comment for post %s ...", post["post_id"])
        post["top_comment"] = _get_top_comment(permalink)
        if post["top_comment"]:
            logger.info(
                "  [%d] Comment (%d chars): %s",
                i + 1,
                len(post["top_comment"]),
                post["top_comment"][:80],
            )
        time.sleep(1.5)  # Polite delay
    return posts
