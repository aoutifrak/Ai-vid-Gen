"""
grok_cookie_manager.py — Persist and load Grok authentication cookies.

Stores browser cookies captured after manual login to grok.com in a JSON
file under credentials/grok_cookies.json.  Supports TTL-based expiry so
the pipeline can detect stale cookies and re-prompt for login.
"""

import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

DEFAULT_COOKIE_TTL = 604800  # 7 days in seconds


class GrokCookieManager:
    """Manage Grok authentication cookies stored as a JSON file."""

    def __init__(self, credentials_dir: Path, cookie_ttl: int = DEFAULT_COOKIE_TTL):
        self._creds_dir = credentials_dir
        self._creds_dir.mkdir(parents=True, exist_ok=True)
        self._cookie_file = self._creds_dir / "grok_cookies.json"
        self._cookie_ttl = cookie_ttl

    # ── Persistence ──────────────────────────────────────────────────

    def save_cookies(self, cookies: list[dict]) -> None:
        """Write cookies to disk."""
        data = {
            "cookies": cookies,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "saved_ts": int(time.time()),
            "grok_url": "https://grok.com",
        }
        self._cookie_file.write_text(json.dumps(data, indent=2))
        logger.info("Saved %d Grok cookies to %s", len(cookies), self._cookie_file)

    def load_cookies(self) -> list[dict]:
        """Return saved cookies, or empty list if none stored."""
        if not self._cookie_file.exists():
            return []
        try:
            data = json.loads(self._cookie_file.read_text())
            return data.get("cookies", [])
        except Exception as e:
            logger.warning("Failed to load Grok cookies: %s", e)
            return []

    def has_valid_cookies(self) -> bool:
        """True if cookies exist and haven't exceeded their TTL."""
        if not self._cookie_file.exists():
            return False
        try:
            data = json.loads(self._cookie_file.read_text())
            saved_ts = data.get("saved_ts", 0)
            cookies = data.get("cookies", [])
            if not cookies:
                return False
            age = int(time.time()) - saved_ts
            if age > self._cookie_ttl:
                logger.info(
                    "Grok cookies expired (age=%ds, ttl=%ds)", age, self._cookie_ttl,
                )
                return False
            return True
        except Exception:
            return False

    def clear_cookies(self) -> None:
        """Delete stored cookies."""
        if self._cookie_file.exists():
            self._cookie_file.unlink()
            logger.info("Cleared Grok cookies")

    def cookie_age_seconds(self) -> Optional[int]:
        """Return age of cookies in seconds, or None."""
        if not self._cookie_file.exists():
            return None
        try:
            data = json.loads(self._cookie_file.read_text())
            return int(time.time()) - data.get("saved_ts", 0)
        except Exception:
            return None
