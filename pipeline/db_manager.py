"""
db_manager.py — JSON-based database for tracking used videos.

Prevents reuse of videos across daily runs.  Stores metadata for each
video that has been included in a compilation.
"""

import json
import logging
from pathlib import Path
from datetime import datetime

from pipeline.config import DB_FILE

logger = logging.getLogger(__name__)


def _load_db() -> dict:
    """Load the JSON database from disk."""
    if DB_FILE.exists():
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            logger.warning("DB file corrupt, starting fresh: %s", e)
    return {"videos": [], "runs": []}


def _save_db(db: dict) -> None:
    """Persist the JSON database to disk."""
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(DB_FILE, "w", encoding="utf-8") as f:
        json.dump(db, f, indent=2, ensure_ascii=False, default=str)
    logger.debug("Database saved (%d videos tracked).", len(db.get("videos", [])))


def get_used_video_urls() -> set[str]:
    """Return a set of all video URLs that have been used before."""
    db = _load_db()
    return {v["video_url"] for v in db.get("videos", []) if "video_url" in v}


def get_used_post_ids() -> set[str]:
    """Return a set of all Reddit post IDs that have been used before."""
    db = _load_db()
    return {v["post_id"] for v in db.get("videos", []) if "post_id" in v}


def mark_video_used(
    post_id: str,
    video_url: str,
    headline: str = "",
    platform: str = "Reddit",
    duration: float = 0,
    description: str = "",
    subreddit: str = "",
) -> None:
    """Add a video to the used-videos database."""
    db = _load_db()
    db["videos"].append(
        {
            "post_id": post_id,
            "headline": headline,
            "video_url": video_url,
            "platform": platform,
            "duration": round(duration, 2),
            "description": description[:500],
            "subreddit": subreddit,
            "used_at": datetime.now().isoformat(),
        }
    )
    _save_db(db)
    logger.info("Marked video as used: %s", video_url[:80])


def log_run(headline: str, output_path: str, clip_count: int, duration: float) -> None:
    """Log a completed compilation run."""
    db = _load_db()
    db.setdefault("runs", []).append(
        {
            "headline": headline,
            "output_path": output_path,
            "clip_count": clip_count,
            "duration_seconds": round(duration, 2),
            "created_at": datetime.now().isoformat(),
        }
    )
    _save_db(db)


def get_run_count() -> int:
    """Return the number of compilations produced so far."""
    db = _load_db()
    return len(db.get("runs", []))


def get_next_subreddit(subreddits: list[str]) -> str:
    """
    Return the next subreddit to use, rotating through the list.
    Tracks the last-used index in the database.
    """
    if not subreddits:
        return ""
    db = _load_db()
    last_index = db.get("last_subreddit_index", -1)
    next_index = (last_index + 1) % len(subreddits)
    # Persist immediately so concurrent runs don't collide
    db["last_subreddit_index"] = next_index
    _save_db(db)
    return subreddits[next_index]


# ---------------------------------------------------------------------------
# Sort / time-filter rotation
# ---------------------------------------------------------------------------

def get_next_sort_time(
    sorts: list[str],
    time_filters: list[str],
) -> tuple[str, str]:
    """
    Rotate through all (sort, time_filter) combinations.
    For non-'top' sorts, time_filter is ignored by Reddit but we still
    cycle through them to keep rotation simple.

    Returns (sort, time_filter).
    """
    combos = []
    for s in sorts:
        if s == "top":
            # top has meaningful time filters
            for t in time_filters:
                combos.append((s, t))
        else:
            # hot/new/rising don't use time_filter — just add once
            combos.append((s, ""))
    if not combos:
        combos = [("hot", "")]

    db = _load_db()
    last_idx = db.get("last_sort_time_index", -1)
    next_idx = (last_idx + 1) % len(combos)
    db["last_sort_time_index"] = next_idx
    _save_db(db)
    return combos[next_idx]


# ---------------------------------------------------------------------------
# Pagination cursor persistence
# ---------------------------------------------------------------------------

def get_pagination_cursor(subreddit: str, sort: str, time_filter: str) -> str | None:
    """
    Return the saved Reddit 'after' cursor for a (subreddit, sort, time_filter)
    so we can resume where we left off and always get new clips.
    """
    db = _load_db()
    cursors = db.get("pagination_cursors", {})
    key = f"{subreddit}:{sort}:{time_filter}"
    return cursors.get(key)


def save_pagination_cursor(
    subreddit: str, sort: str, time_filter: str, cursor: str | None
) -> None:
    """
    Save (or clear) the pagination cursor for a (subreddit, sort, time_filter).
    Pass cursor=None to reset (when we've exhausted all pages).
    """
    db = _load_db()
    cursors = db.setdefault("pagination_cursors", {})
    key = f"{subreddit}:{sort}:{time_filter}"
    if cursor:
        cursors[key] = cursor
    else:
        cursors.pop(key, None)
    _save_db(db)
