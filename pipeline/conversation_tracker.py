"""
conversation_tracker.py — Track all ChatGPT conversation URLs and content.

Stores a JSON manifest of every conversation used during the pipeline:
  - scene_id: which scene the conversation is for
  - role: 'director' (generates description) or 'author' (verifies/improves)
  - url: the ChatGPT conversation URL
  - prompt_sent: what was sent to ChatGPT
  - response: what ChatGPT returned
  - timestamp: when the conversation happened

Saved to data/conversations.json for reference and auditing.
"""

import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class ConversationTracker:
    """Track and persist ChatGPT conversation metadata."""

    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._file = data_dir / "conversations.json"
        self._conversations: list[dict] = []
        self._load()

    def _load(self):
        if self._file.exists():
            try:
                with open(self._file, "r") as f:
                    self._conversations = json.load(f)
                logger.debug("Loaded %d conversations", len(self._conversations))
            except Exception:
                self._conversations = []

    def _save(self):
        with open(self._file, "w") as f:
            json.dump(self._conversations, f, indent=2, ensure_ascii=False)

    def add(
        self,
        scene_id: int,
        role: str,
        url: str,
        prompt_sent: str,
        response: str,
    ):
        """Record a conversation.

        Args:
            scene_id: Scene this conversation is for.
            role: 'director' or 'author'.
            url: ChatGPT conversation URL.
            prompt_sent: The message sent to ChatGPT.
            response: ChatGPT's response text.
        """
        entry = {
            "scene_id": scene_id,
            "role": role,
            "url": url,
            "prompt_sent": prompt_sent[:2000],
            "response": response[:5000],
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._conversations.append(entry)
        self._save()
        logger.info(
            "💬 Saved %s conversation for scene %d: %s",
            role, scene_id, url,
        )

    def get_for_scene(self, scene_id: int) -> list[dict]:
        """Get all conversations for a scene."""
        return [c for c in self._conversations if c["scene_id"] == scene_id]

    def get_all(self) -> list[dict]:
        return list(self._conversations)

    def clear(self):
        self._conversations = []
        self._save()
