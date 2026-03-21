"""File lock and JSON helpers for cross-process safe updates."""

from __future__ import annotations

import fcntl
import json
from pathlib import Path
from typing import Callable, TypeVar, Any

T = TypeVar("T")


class LockedJsonStore:
    """JSON store guarded by a lock file for multi-process safety."""

    def __init__(self, json_path: Path):
        self.json_path = json_path
        self.lock_path = json_path.with_suffix(json_path.suffix + ".lock")
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.touch(exist_ok=True)

    def load(self, default: Any) -> Any:
        with self.lock_path.open("r", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
            try:
                if not self.json_path.exists():
                    return default
                with self.json_path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def write(self, data: Any) -> None:
        with self.lock_path.open("r", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                with self.json_path.open("w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)

    def update(self, default: T, updater: Callable[[T], T]) -> T:
        with self.lock_path.open("r", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                if self.json_path.exists():
                    with self.json_path.open("r", encoding="utf-8") as f:
                        data = json.load(f)
                else:
                    data = default
                updated = updater(data)
                with self.json_path.open("w", encoding="utf-8") as f:
                    json.dump(updated, f, indent=2)
                return updated
            finally:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
