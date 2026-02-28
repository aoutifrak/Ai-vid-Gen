"""
resume_manager.py — Track pipeline progress and enable resumption.

Saves the pipeline state after each successful clip so that a crashed
or interrupted run can resume from the last completed clip without
re-generating anything already done.
"""

import json
import logging
import time
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Optional, List, Set

logger = logging.getLogger(__name__)


@dataclass
class PipelineState:
    """Serializable pipeline execution state."""
    run_id: str                     # unique run identifier
    started_at: str                 # ISO timestamp
    last_updated: str = ""          # ISO timestamp of last save
    status: str = "running"         # running, completed, failed, paused
    current_scene_id: int = 0       # scene currently being processed
    current_clip_id: str = ""       # clip currently being generated
    completed_clips: list = None    # list of completed clip_id strings
    failed_clips: list = None       # list of failed clip_id strings
    total_clips: int = 0            # total clips in schedule
    error: str = ""                 # last error message

    def __post_init__(self):
        if self.completed_clips is None:
            self.completed_clips = []
        if self.failed_clips is None:
            self.failed_clips = []


class ResumeManager:
    """
    Manage pipeline state for crash recovery.

    Saves state to a JSON file after each clip completes.
    On startup, checks for existing state to resume from.
    """

    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "pipeline_state.json"
        self._state: Optional[PipelineState] = None

    # ── State management ─────────────────────────────────────────────

    def start_new_run(self, total_clips: int) -> PipelineState:
        """Initialize a new pipeline run."""
        run_id = time.strftime("run_%Y%m%d_%H%M%S")
        self._state = PipelineState(
            run_id=run_id,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            total_clips=total_clips,
        )
        self._save()
        logger.info("New pipeline run: %s (%d clips)", run_id, total_clips)
        return self._state

    def load_existing(self) -> Optional[PipelineState]:
        """Load existing pipeline state if available."""
        if not self.state_file.exists():
            return None
        try:
            with open(self.state_file, "r") as f:
                data = json.load(f)
            self._state = PipelineState(**data)
            logger.info(
                "Loaded existing run: %s — %d/%d completed",
                self._state.run_id,
                len(self._state.completed_clips),
                self._state.total_clips,
            )
            return self._state
        except Exception as e:
            logger.warning("Could not load state: %s", e)
            return None

    def get_state(self) -> Optional[PipelineState]:
        """Get the current pipeline state."""
        return self._state

    # ── Progress tracking ────────────────────────────────────────────

    def mark_clip_started(self, scene_id: int, clip_id: str):
        """Record that a clip has started generating."""
        if not self._state:
            return
        self._state.current_scene_id = scene_id
        self._state.current_clip_id = clip_id
        self._save()

    def mark_clip_completed(self, clip_id: str):
        """Record that a clip has been successfully generated."""
        if not self._state:
            return
        if clip_id not in self._state.completed_clips:
            self._state.completed_clips.append(clip_id)
        self._state.current_clip_id = ""
        self._state.last_updated = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()
        logger.debug(
            "Clip completed: %s (%d/%d)",
            clip_id,
            len(self._state.completed_clips),
            self._state.total_clips,
        )

    def mark_clip_failed(self, clip_id: str, error: str = ""):
        """Record that a clip generation failed."""
        if not self._state:
            return
        if clip_id not in self._state.failed_clips:
            self._state.failed_clips.append(clip_id)
        self._state.error = error
        self._state.last_updated = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()

    def mark_completed(self):
        """Mark the entire pipeline run as completed."""
        if not self._state:
            return
        self._state.status = "completed"
        self._state.last_updated = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()
        logger.info("Pipeline run completed: %s", self._state.run_id)

    def mark_failed(self, error: str = ""):
        """Mark the entire pipeline run as failed."""
        if not self._state:
            return
        self._state.status = "failed"
        self._state.error = error
        self._state.last_updated = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()

    def mark_paused(self, reason: str = ""):
        """Mark the pipeline run as paused (interrupted / recoverable)."""
        if not self._state:
            return
        self._state.status = "paused"
        self._state.error = reason
        self._state.last_updated = time.strftime("%Y-%m-%dT%H:%M:%S")
        self._save()
        logger.info("Pipeline paused: %s (%d/%d completed)",
                    self._state.run_id,
                    len(self._state.completed_clips),
                    self._state.total_clips)

    # ── Queries ──────────────────────────────────────────────────────

    def is_clip_done(self, clip_id: str) -> bool:
        """Check if a clip was already completed."""
        if not self._state:
            return False
        return clip_id in self._state.completed_clips

    def get_completed_clips(self) -> Set[str]:
        """Get the set of completed clip IDs."""
        if not self._state:
            return set()
        return set(self._state.completed_clips)

    def can_resume(self) -> bool:
        """Check if there's an incomplete run that can be resumed."""
        state = self.load_existing()
        if not state:
            return False
        return (
            state.status in ("running", "paused", "failed")
            and len(state.completed_clips) < state.total_clips
        )

    def get_resume_info(self) -> dict:
        """Get a summary of what would be resumed."""
        if not self._state:
            return {"can_resume": False}
        return {
            "can_resume": self._state.status in ("running", "paused", "failed"),
            "run_id": self._state.run_id,
            "started_at": self._state.started_at,
            "completed": len(self._state.completed_clips),
            "total": self._state.total_clips,
            "remaining": self._state.total_clips - len(self._state.completed_clips),
            "last_clip": self._state.current_clip_id,
            "status": self._state.status,
        }

    def clear(self):
        """Delete pipeline state (for fresh start)."""
        self._state = None
        if self.state_file.exists():
            self.state_file.unlink()
        logger.info("Pipeline state cleared")

    # ── Internal ─────────────────────────────────────────────────────

    def _save(self):
        """Persist state to disk."""
        if not self._state:
            return
        try:
            with open(self.state_file, "w") as f:
                json.dump(asdict(self._state), f, indent=2)
        except Exception as e:
            logger.error("Could not save state: %s", e)
