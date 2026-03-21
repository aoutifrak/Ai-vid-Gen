"""Pipeline state and regeneration helpers used by API/worker."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from api.file_lock import LockedJsonStore
from pipeline.config import PROJECT_ROOT, CLIPS_DIR


class PipelineService:
    def __init__(self):
        self.state_path = PROJECT_ROOT / "data" / "pipeline_state.json"
        self.clips_meta_path = CLIPS_DIR / "clips_meta.json"
        self.state_store = LockedJsonStore(self.state_path)
        self.clips_store = LockedJsonStore(self.clips_meta_path)

    def get_pipeline_state(self) -> dict[str, Any]:
        return self.state_store.load({})

    def get_clips_meta(self) -> dict[str, Any]:
        return self.clips_store.load({"clips": []})

    @staticmethod
    def clip_id_for_scene(scene_id: int) -> str:
        return f"scene{scene_id}_clip000"

    def invalidate_scenes(self, scene_ids: list[int]) -> dict[str, Any]:
        clip_ids = {self.clip_id_for_scene(sid) for sid in scene_ids}

        removed_dirs = []
        for sid in scene_ids:
            scene_dir = CLIPS_DIR / f"scene{sid}"
            if scene_dir.exists():
                shutil.rmtree(scene_dir, ignore_errors=True)
                removed_dirs.append(str(scene_dir))

        def _update_clips(data: dict[str, Any]) -> dict[str, Any]:
            clips = data.get("clips", [])
            data["clips"] = [
                c for c in clips
                if c.get("clip_id") not in clip_ids and int(c.get("scene_id", 0)) not in scene_ids
            ]
            return data

        clips_data = self.clips_store.update({"clips": []}, _update_clips)

        def _update_state(data: dict[str, Any]) -> dict[str, Any]:
            completed = data.get("completed_clips") or []
            failed = data.get("failed_clips") or []
            data["completed_clips"] = [c for c in completed if c not in clip_ids]
            data["failed_clips"] = [c for c in failed if c not in clip_ids]

            current = data.get("current_clip_id", "")
            if current in clip_ids:
                data["current_clip_id"] = ""
                data["current_scene_id"] = 0
            return data

        state_data = self.state_store.update({}, _update_state)

        return {
            "scene_ids": scene_ids,
            "clip_ids": sorted(list(clip_ids)),
            "removed_scene_dirs": removed_dirs,
            "remaining_clips": len(clips_data.get("clips", [])),
            "state_status": state_data.get("status", "unknown"),
        }

    def summarize_progress(self) -> dict[str, Any]:
        state = self.get_pipeline_state()
        clips = self.get_clips_meta().get("clips", [])

        completed = [c for c in clips if c.get("status") == "done"]
        failed = [c for c in clips if c.get("status") == "failed"]
        generating = [c for c in clips if c.get("status") == "generating"]

        total = int(state.get("total_clips") or 0)
        done = len(state.get("completed_clips") or [])
        progress = (done / total * 100.0) if total else 0.0

        return {
            "state": state,
            "clips_total": len(clips),
            "clips_done": len(completed),
            "clips_failed": len(failed),
            "clips_generating": len(generating),
            "progress_percent": round(progress, 2),
        }
