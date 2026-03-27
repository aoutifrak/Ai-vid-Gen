"""
clip_manager.py — Track, store, and organize generated video clips.

Manages the file system layout for clips and frames, provides
lookup/ordering for the video merger, and persists clip metadata.
"""

import json
import logging
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Dict

logger = logging.getLogger(__name__)


@dataclass
class ClipRecord:
    """Metadata for a single generated clip."""
    clip_id: str
    scene_id: int
    clip_index: int
    duration: float
    video_path: str
    frame_path: str = ""       # comma-separated paths to extracted frames
    prompt_used: str = ""
    summary: str = ""
    grok_url: str = ""         # URL to video on Grok platform (if available)
    status: str = "pending"    # pending, generating, done, failed
    error: str = ""
    timestamp: str = ""


@dataclass
class SceneClips:
    """All clips for one scene."""
    scene_id: int
    clips: List[ClipRecord] = field(default_factory=list)

    @property
    def completed(self) -> List[ClipRecord]:
        return [c for c in self.clips if c.status == "done"]

    @property
    def all_done(self) -> bool:
        return all(c.status == "done" for c in self.clips)

    @property
    def last_completed(self) -> Optional[ClipRecord]:
        done = self.completed
        return done[-1] if done else None


class ClipManager:
    """Manage clips on disk and in metadata."""

    def __init__(self, output_dir: str | Path):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._scenes: Dict[int, SceneClips] = {}
        self._meta_file = self.output_dir / "clips_meta.json"
        self._load()

    def _load(self):
        if self._meta_file.exists():
            try:
                with open(self._meta_file, "r") as f:
                    data = json.load(f)
                for rec_data in data.get("clips", []):
                    rec = ClipRecord(**rec_data)
                    sid = rec.scene_id
                    if sid not in self._scenes:
                        self._scenes[sid] = SceneClips(scene_id=sid)
                    self._scenes[sid].clips.append(rec)
                logger.info("Loaded %d clip records", sum(len(s.clips) for s in self._scenes.values()))
            except Exception as e:
                logger.warning("Could not load clip metadata: %s", e)

    def _save(self):
        all_clips = []
        for sc in self._scenes.values():
            for clip in sc.clips:
                all_clips.append(asdict(clip))
        with open(self._meta_file, "w") as f:
            json.dump({"clips": all_clips}, f, indent=2)

    def register_clip(self, record: ClipRecord):
        sid = record.scene_id
        if sid not in self._scenes:
            self._scenes[sid] = SceneClips(scene_id=sid)
        existing = [c for c in self._scenes[sid].clips if c.clip_id == record.clip_id]
        if existing:
            idx = self._scenes[sid].clips.index(existing[0])
            self._scenes[sid].clips[idx] = record
        else:
            self._scenes[sid].clips.append(record)
        self._save()

    def get_scene_dir(self, scene_id: int) -> Path:
        d = self.output_dir / f"scene{scene_id}"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_clip_path(self, scene_id: int, clip_id: str) -> Path:
        return self.get_scene_dir(scene_id) / f"{clip_id}.mp4"

    def get_frame_path(self, scene_id: int, clip_id: str) -> Path:
        return self.get_scene_dir(scene_id) / f"{clip_id}_lastframe.jpg"

    def get_frame_dir(self, scene_id: int) -> Path:
        return self.get_scene_dir(scene_id)

    def get_scene_clips(self, scene_id: int) -> SceneClips:
        return self._scenes.get(scene_id, SceneClips(scene_id=scene_id))

    def get_clip(self, clip_id: str) -> Optional[ClipRecord]:
        for sc in self._scenes.values():
            for clip in sc.clips:
                if clip.clip_id == clip_id:
                    return clip
        return None

    def get_last_completed_clip(self, scene_id: int) -> Optional[ClipRecord]:
        sc = self._scenes.get(scene_id)
        return sc.last_completed if sc else None

    def get_all_completed_paths(self) -> List[Path]:
        paths = []
        for sid in sorted(self._scenes.keys()):
            for clip in self._scenes[sid].completed:
                p = Path(clip.video_path)
                if p.exists():
                    paths.append(p)
        return paths

    def get_completed_clip_ids(self) -> set:
        ids = set()
        for sc in self._scenes.values():
            for clip in sc.clips:
                if clip.status == "done":
                    ids.add(clip.clip_id)
        return ids
