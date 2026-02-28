"""
pipeline_logger.py — Structured logging for the cinematic video pipeline.

Provides per-scene and per-clip log tracking with contextual formatting,
progress reporting, and timing information.
"""

import logging
import sys
import time
from pathlib import Path
from typing import Optional


class PipelineFormatter(logging.Formatter):
    """Custom formatter with scene/clip context and colored level names."""

    COLORS = {
        "DEBUG": "\033[36m",      # cyan
        "INFO": "\033[32m",       # green
        "WARNING": "\033[33m",    # yellow
        "ERROR": "\033[31m",      # red
        "CRITICAL": "\033[1;31m", # bold red
    }
    RESET = "\033[0m"
    ICONS = {
        "DEBUG": "🔍",
        "INFO": "📋",
        "WARNING": "⚠️",
        "ERROR": "❌",
        "CRITICAL": "💥",
    }

    def __init__(self, use_colors: bool = True):
        super().__init__()
        self.use_colors = use_colors

    def format(self, record):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        level = record.levelname
        name = record.name

        # Extract scene/clip context if available
        scene = getattr(record, "scene_id", "")
        clip = getattr(record, "clip_id", "")
        context = ""
        if scene and clip:
            context = f" [Scene {scene} / {clip}]"
        elif scene:
            context = f" [Scene {scene}]"

        msg = record.getMessage()

        if self.use_colors and sys.stderr.isatty():
            color = self.COLORS.get(level, "")
            icon = self.ICONS.get(level, "")
            return f"{ts} {color}{icon} {level:8s}{self.RESET} {name}{context}: {msg}"
        else:
            return f"{ts} [{level:8s}] {name}{context}: {msg}"


class SceneLogger(logging.LoggerAdapter):
    """Logger adapter that adds scene_id context to all messages."""

    def __init__(self, logger: logging.Logger, scene_id: int):
        super().__init__(logger, {"scene_id": scene_id})

    def process(self, msg, kwargs):
        kwargs.setdefault("extra", {})
        kwargs["extra"]["scene_id"] = self.extra["scene_id"]
        kwargs["extra"].setdefault("clip_id", "")
        return msg, kwargs


class ClipLogger(logging.LoggerAdapter):
    """Logger adapter that adds scene_id + clip_id context."""

    def __init__(self, logger: logging.Logger, scene_id: int, clip_id: str):
        super().__init__(logger, {"scene_id": scene_id, "clip_id": clip_id})

    def process(self, msg, kwargs):
        kwargs.setdefault("extra", {})
        kwargs["extra"]["scene_id"] = self.extra["scene_id"]
        kwargs["extra"]["clip_id"] = self.extra["clip_id"]
        return msg, kwargs


class ProgressTracker:
    """Track and report pipeline progress."""

    def __init__(self, total_clips: int, logger: logging.Logger):
        self.total = total_clips
        self.completed = 0
        self.failed = 0
        self.start_time = time.time()
        self.logger = logger

    def clip_done(self, clip_id: str):
        self.completed += 1
        elapsed = time.time() - self.start_time
        avg_time = elapsed / self.completed if self.completed else 0
        remaining = (self.total - self.completed) * avg_time

        self.logger.info(
            "Progress: %d/%d clips (%.0f%%) | Elapsed: %s | ETA: %s | Last: %s",
            self.completed,
            self.total,
            (self.completed / self.total * 100) if self.total else 0,
            _format_duration(elapsed),
            _format_duration(remaining),
            clip_id,
        )

    def clip_failed(self, clip_id: str, error: str):
        self.failed += 1
        self.logger.error(
            "Clip FAILED: %s — %s (total failures: %d)",
            clip_id, error, self.failed,
        )

    def summary(self) -> str:
        elapsed = time.time() - self.start_time
        return (
            f"Pipeline complete: {self.completed}/{self.total} clips done, "
            f"{self.failed} failed, {_format_duration(elapsed)} elapsed"
        )


def setup_logging(
    log_file: Optional[str | Path] = None,
    level: str = "INFO",
    use_colors: bool = True,
) -> logging.Logger:
    """
    Configure the pipeline logging system.

    Args:
        log_file: Path to write log file (optional).
        level: Logging level name.
        use_colors: Enable colored console output.

    Returns:
        Root pipeline logger.
    """
    root = logging.getLogger("pipeline")
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Remove existing handlers
    root.handlers.clear()

    # Console handler
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(PipelineFormatter(use_colors=use_colors))
    root.addHandler(console)

    # File handler (if specified)
    if log_file:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(PipelineFormatter(use_colors=False))
        root.addHandler(fh)

    return root


def _format_duration(seconds: float) -> str:
    """Format seconds into human-readable duration string."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    elif seconds < 3600:
        m, s = divmod(int(seconds), 60)
        return f"{m}m {s}s"
    else:
        h, remainder = divmod(int(seconds), 3600)
        m, s = divmod(remainder, 60)
        return f"{h}h {m}m {s}s"
