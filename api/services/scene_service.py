"""Scene CRUD and prompt.json persistence helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from api.file_lock import LockedJsonStore
from pipeline.config import PROJECT_ROOT


class SceneService:
    def __init__(self, prompt_path: Path | None = None):
        self.prompt_path = prompt_path or (PROJECT_ROOT / "prompt.json")
        self.store = LockedJsonStore(self.prompt_path)

    @staticmethod
    def _normalize_doc(raw: Any) -> dict[str, Any]:
        if isinstance(raw, list):
            return {"format": "list", "scenes": raw, "meta": {}}
        if isinstance(raw, dict):
            doc = dict(raw)
            scenes = doc.get("scenes", [])
            meta = {k: v for k, v in doc.items() if k != "scenes"}
            return {"format": "dict", "scenes": scenes, "meta": meta}
        return {"format": "list", "scenes": [], "meta": {}}

    @staticmethod
    def _renumber(scenes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for idx, scene in enumerate(scenes, start=1):
            scene["scene_id"] = idx
        return scenes

    def _load_doc(self) -> dict[str, Any]:
        raw = self.store.load([])
        doc = self._normalize_doc(raw)
        doc["scenes"] = self._renumber(doc["scenes"])
        return doc

    def _write_doc(self, doc: dict[str, Any]) -> None:
        scenes = self._renumber(doc.get("scenes", []))
        if doc.get("format") == "dict":
            out = dict(doc.get("meta", {}))
            out["scenes"] = scenes
        else:
            out = scenes
        self.store.write(out)

    def get_all(self) -> dict[str, Any]:
        doc = self._load_doc()
        total_duration = sum(int(s.get("scene_duration_seconds") or 0) for s in doc["scenes"])
        return {
            "scenes": doc["scenes"],
            "count": len(doc["scenes"]),
            "total_duration": total_duration,
            "format": doc["format"],
        }

    def get_one(self, scene_id: int) -> dict[str, Any] | None:
        doc = self._load_doc()
        for scene in doc["scenes"]:
            if int(scene.get("scene_id", 0)) == scene_id:
                return scene
        return None

    def create_scene(self, scene_data: dict[str, Any]) -> dict[str, Any]:
        doc = self._load_doc()
        scenes = doc["scenes"]
        scene = dict(scene_data)
        scene["scene_id"] = len(scenes) + 1
        scenes.append(scene)
        doc["scenes"] = scenes
        self._write_doc(doc)
        return scene

    def update_scene(self, scene_id: int, patch: dict[str, Any]) -> dict[str, Any] | None:
        doc = self._load_doc()
        updated = None
        for scene in doc["scenes"]:
            if int(scene.get("scene_id", 0)) == scene_id:
                for key, value in patch.items():
                    if value is not None:
                        scene[key] = value
                updated = scene
                break
        if updated is None:
            return None
        self._write_doc(doc)
        return updated

    def delete_scene(self, scene_id: int) -> bool:
        doc = self._load_doc()
        before = len(doc["scenes"])
        doc["scenes"] = [s for s in doc["scenes"] if int(s.get("scene_id", 0)) != scene_id]
        if len(doc["scenes"]) == before:
            return False
        self._write_doc(doc)
        return True

    def scene_chain_for_regeneration(self, start_scene_id: int) -> list[int]:
        doc = self._load_doc()
        scenes = sorted(doc["scenes"], key=lambda x: int(x.get("scene_id", 0)))
        id_to_index = {int(s.get("scene_id", 0)): i for i, s in enumerate(scenes)}
        if start_scene_id not in id_to_index:
            return []

        idx = id_to_index[start_scene_id]
        selected = [start_scene_id]
        for j in range(idx + 1, len(scenes)):
            scene = scenes[j]
            if bool(scene.get("continuous_with_previous", False)):
                selected.append(int(scene.get("scene_id", 0)))
            else:
                break
        return selected

    def export_prompt_json(self) -> str:
        # Useful for the frontend to show raw prompt if needed.
        raw = self.store.load([])
        return json.dumps(raw, indent=2)
