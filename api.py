#!/usr/bin/env python3
"""
api.py — FastAPI server that exposes the video generation pipeline as a REST API
and serves the frontend UI.

Usage:
    python api.py
    # or
    uvicorn api:app --host 0.0.0.0 --port 8000 --reload

Endpoints:
    GET  /                              Serve the frontend UI
    GET  /api/prompt                    Get current scenes (prompt.json)
    POST /api/prompt                    Replace all scenes
    POST /api/scenes                    Add a new scene
    GET  /api/scenes/{scene_id}         Get a single scene
    PUT  /api/scenes/{scene_id}         Update a single scene
    DELETE /api/scenes/{scene_id}       Delete a scene
    POST /api/generate                  Start full pipeline generation
    POST /api/generate/{scene_id}       Regenerate / re-render a single scene
    GET  /api/status                    Get current pipeline status
    GET  /api/video/final               Stream the generated final video (temp)
    GET  /api/video/scene/{scene_id}    Stream a scene's generated clip
    POST /api/save                      Save (keep) the final video permanently
"""

import json
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("api")

PROJECT_ROOT = Path(__file__).resolve().parent
PROMPT_FILE = PROJECT_ROOT / "prompt.json"
STATIC_DIR = PROJECT_ROOT / "static"
CLIPS_DIR = PROJECT_ROOT / "data" / "temp_clips"
OUTPUT_DIR = PROJECT_ROOT / "output"
# Temporary merged video (auto-deleted if user doesn't save)
TEMP_FINAL_VIDEO = OUTPUT_DIR / "temp_final_video.mp4"
# Permanent saved video
SAVED_FINAL_VIDEO = OUTPUT_DIR / "final_video.mp4"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class AnimationInstructionsModel(BaseModel):
    main_actions: List[str] = []
    camera_effects: List[str] = []
    style: str = ""
    emotion_tone: str = ""


class AudioGuideModel(BaseModel):
    background_music: str = ""
    sound_effects: str = ""


class SceneModel(BaseModel):
    scene_id: int
    description: str
    narration: str = ""
    negative_prompt: str = ""
    reference_image: str = ""
    continuous_with_previous: bool = False
    animation_instructions: Optional[AnimationInstructionsModel] = None
    audio_guide: Optional[AudioGuideModel] = None
    end_frame: str = ""
    scene_duration_seconds: int = 7


class PromptModel(BaseModel):
    scenes: List[SceneModel]


class GenerateRequest(BaseModel):
    headless: bool = True
    fresh: bool = False
    profile: Optional[str] = None


# ---------------------------------------------------------------------------
# Pipeline state (in-memory)
# ---------------------------------------------------------------------------

_state: Dict[str, Any] = {
    "status": "idle",       # idle | running | completed | failed | paused
    "run_id": None,
    "total_clips": 0,
    "completed_clips": 0,
    "failed_clips": 0,
    "current_scene": None,
    "current_clip": None,
    "log": [],
    "error": None,
    "started_at": None,
    "finished_at": None,
    # Per-scene generation status keyed by str(scene_id)
    "scenes": {},
    # Final video paths
    "final_video_ready": False,   # temp merged video exists
    "final_video_saved": False,   # user has saved the final video permanently
}
_state_lock = threading.Lock()
_pipeline_thread: Optional[threading.Thread] = None


def _log(message: str, level: str = "info"):
    ts = time.strftime("%H:%M:%S")
    entry = {"ts": ts, "level": level, "msg": message}
    with _state_lock:
        _state["log"].append(entry)
        if len(_state["log"]) > 500:
            _state["log"] = _state["log"][-500:]
    getattr(logger, level, logger.info)(message)


def _set_state(**kwargs):
    with _state_lock:
        _state.update(kwargs)


def _set_scene_status(scene_id: int, status: str, clip_path: str = ""):
    with _state_lock:
        _state["scenes"][str(scene_id)] = {
            "status": status,
            "clip_path": clip_path,
            "has_video": bool(clip_path and Path(clip_path).exists()),
            "updated_at": time.strftime("%H:%M:%S"),
        }


def _delete_all_clips():
    """Delete all generated scene clips from the temp clips directory."""
    deleted = 0
    for mp4 in CLIPS_DIR.glob("**/*.mp4"):
        try:
            mp4.unlink()
            deleted += 1
        except Exception as e:
            logger.warning("Could not delete clip %s: %s", mp4, e)
    # Also clean up metadata and frames
    for pattern in ("**/*.json", "**/*.jpg", "**/*.png"):
        for f in CLIPS_DIR.glob(pattern):
            try:
                f.unlink()
            except Exception:
                pass
    if deleted:
        _log(f"🗑️  Deleted {deleted} scene clip(s) after merging")


# ---------------------------------------------------------------------------
# Prompt helpers
# ---------------------------------------------------------------------------


def _load_scenes() -> List[dict]:
    if not PROMPT_FILE.exists():
        return []
    with open(PROMPT_FILE, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        return raw.get("scenes", [])
    return []


def _save_scenes(scenes: List[dict]):
    PROMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(PROMPT_FILE, "w", encoding="utf-8") as f:
        json.dump(scenes, f, indent=2, ensure_ascii=False)


def _next_scene_id(scenes: List[dict]) -> int:
    if not scenes:
        return 1
    return max(s.get("scene_id", 0) for s in scenes) + 1


# ---------------------------------------------------------------------------
# Pipeline runners
# ---------------------------------------------------------------------------


def _run_full_pipeline(request: GenerateRequest):
    """Run the full video generation pipeline in a background thread."""
    try:
        from pipeline.config import get_config, CLIPS_DIR as CFG_CLIPS_DIR
        from pipeline.prompt_loader import load_prompt
        from pipeline.scene_scheduler import build_schedule
        from pipeline.grok_prompt_builder import build_prompt
        from pipeline.chrome_video_generator import ChromeVideoGenerator
        from pipeline.frame_extractor import extract_key_frames, check_ffmpeg
        from pipeline.clip_manager import ClipManager, ClipRecord
        from pipeline.video_merger import merge_clips
        from pipeline.account_manager import AccountManager

        config = get_config()
        _log("Pipeline starting…")
        _set_state(
            status="running",
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            error=None,
            final_video_ready=False,
            final_video_saved=False,
        )

        if not check_ffmpeg():
            raise RuntimeError("ffmpeg/ffprobe not found")

        prompt = load_prompt(PROMPT_FILE)
        if not prompt.scenes:
            raise RuntimeError("No scenes in prompt file")

        _log(f"Loaded {len(prompt.scenes)} scenes")

        schedule = build_schedule(prompt, clip_duration=config.get("clip_duration", 7))
        _set_state(total_clips=schedule.total_clips, completed_clips=0, failed_clips=0)

        clip_mgr = ClipManager(CFG_CLIPS_DIR)
        account_mgr = AccountManager(PROJECT_ROOT / "credentials")

        generator = ChromeVideoGenerator(
            profile_name=request.profile or config.get("chrome_profile", "grok_default"),
            headless=request.headless or config.get("chrome_headless", False),
            grok_url=config.get("grok_url", "https://grok.com"),
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=str(CFG_CLIPS_DIR),
            cdp_host=config.get("cdp_host", "127.0.0.1"),
            cdp_port=config.get("cdp_port", 9222),
            docker_chrome=config.get("docker_chrome", False),
        )
        generator.start_browser()

        current_account = account_mgr.get_current_account()
        if current_account and current_account.cookies:
            generator.apply_account_cookies(current_account.cookies)

        last_frame_paths: list = []
        previous_summary = ""

        for scene_plan in schedule.scene_plans:
            scene = scene_plan.scene
            _set_state(current_scene=scene.scene_id)
            _set_scene_status(scene.scene_id, "generating")
            _log(f"Generating scene {scene.scene_id}: {scene.description[:60]}")

            for clip_plan in scene_plan.clips:
                _set_state(current_clip=clip_plan.clip_id)

                use_ref = (scene.continuous_with_previous or clip_plan.clip_index > 0) and bool(last_frame_paths)
                ref_frames: list = []
                if use_ref:
                    valid = [p for p in last_frame_paths if Path(p).exists()]
                    ref_frames = valid[-1:] if valid else []

                grok_prompt_text = build_prompt(
                    prompt=prompt,
                    scene=scene,
                    clip=clip_plan,
                    previous_clip_summary=previous_summary,
                    has_reference_frame=bool(ref_frames),
                )

                clip_path = clip_mgr.get_clip_path(scene.scene_id, clip_plan.clip_id)
                frame_dir = clip_mgr.get_frame_dir(scene.scene_id)

                record = ClipRecord(
                    clip_id=clip_plan.clip_id,
                    scene_id=scene.scene_id,
                    clip_index=clip_plan.clip_index,
                    duration=clip_plan.duration,
                    video_path=str(clip_path),
                    prompt_used=grok_prompt_text[:1000],
                    status="generating",
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                )
                clip_mgr.register_clip(record)

                result = generator.generate_clip(
                    prompt_text=grok_prompt_text,
                    output_path=clip_path,
                    reference_frames=ref_frames or None,
                    clip_duration=clip_plan.duration,
                )

                if result.success:
                    extracted = extract_key_frames(clip_path, output_dir=frame_dir)
                    only_last = [str(f) for f in extracted if Path(f).exists()]
                    last_frame_paths = only_last[-1:] if only_last else []
                    previous_summary = result.summary or f"Scene {scene.scene_id}"

                    record.status = "done"
                    record.video_path = result.video_path or str(clip_path)
                    record.frame_path = ",".join(last_frame_paths)
                    record.summary = previous_summary
                    clip_mgr.register_clip(record)

                    _set_scene_status(scene.scene_id, "done", record.video_path)
                    with _state_lock:
                        _state["completed_clips"] += 1
                    _log(f"✅ Scene {scene.scene_id} done in {result.generation_time:.0f}s")
                else:
                    record.status = "failed"
                    record.error = result.error
                    clip_mgr.register_clip(record)
                    _set_scene_status(scene.scene_id, "failed")
                    with _state_lock:
                        _state["failed_clips"] += 1
                    _log(f"❌ Scene {scene.scene_id} failed: {result.error}", "error")

        generator.stop_browser()

        # Merge all clips into a temp final video
        _log("Merging clips into final video…")
        clip_paths = clip_mgr.get_all_completed_paths()
        if clip_paths:
            TEMP_FINAL_VIDEO.parent.mkdir(parents=True, exist_ok=True)
            merged = merge_clips(clip_paths=clip_paths, output_path=TEMP_FINAL_VIDEO)
            if merged:
                _log(f"🎬 Final video ready — click Save to keep it")
                _set_state(final_video_ready=True)
                # Delete all intermediate clips now that we have the merged video
                _delete_all_clips()
            else:
                _log("Merge failed", "error")
        else:
            _log("No completed clips to merge", "warning")

        _set_state(status="completed", finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))

    except Exception as exc:
        _log(f"Pipeline error: {exc}", "error")
        _set_state(status="failed", error=str(exc), finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))


def _run_single_scene(scene_id: int, request: GenerateRequest):
    """Regenerate a single scene in a background thread."""
    try:
        from pipeline.config import get_config, CLIPS_DIR as CFG_CLIPS_DIR
        from pipeline.prompt_loader import load_prompt
        from pipeline.scene_scheduler import build_schedule
        from pipeline.grok_prompt_builder import build_prompt
        from pipeline.chrome_video_generator import ChromeVideoGenerator
        from pipeline.frame_extractor import extract_key_frames
        from pipeline.clip_manager import ClipManager, ClipRecord
        from pipeline.account_manager import AccountManager

        config = get_config()
        _set_state(status="running", started_at=time.strftime("%Y-%m-%dT%H:%M:%S"), error=None)
        _set_scene_status(scene_id, "generating")
        _log(f"Regenerating scene {scene_id}…")

        prompt = load_prompt(PROMPT_FILE)
        target_scene = next((s for s in prompt.scenes if s.scene_id == scene_id), None)
        if target_scene is None:
            raise ValueError(f"Scene {scene_id} not found in prompt file")

        schedule = build_schedule(prompt)
        target_plan = next(
            (sp for sp in schedule.scene_plans if sp.scene.scene_id == scene_id), None
        )
        if target_plan is None:
            raise ValueError(f"Scene {scene_id} not in schedule")

        clip_mgr = ClipManager(CFG_CLIPS_DIR)
        account_mgr = AccountManager(PROJECT_ROOT / "credentials")

        generator = ChromeVideoGenerator(
            profile_name=request.profile or config.get("chrome_profile", "grok_default"),
            headless=request.headless or config.get("chrome_headless", False),
            grok_url=config.get("grok_url", "https://grok.com"),
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=str(CFG_CLIPS_DIR),
            cdp_host=config.get("cdp_host", "127.0.0.1"),
            cdp_port=config.get("cdp_port", 9222),
            docker_chrome=config.get("docker_chrome", False),
        )
        generator.start_browser()

        current_account = account_mgr.get_current_account()
        if current_account and current_account.cookies:
            generator.apply_account_cookies(current_account.cookies)

        for clip_plan in target_plan.clips:
            grok_prompt_text = build_prompt(
                prompt=prompt,
                scene=target_scene,
                clip=clip_plan,
                previous_clip_summary="",
                has_reference_frame=False,
            )

            clip_path = clip_mgr.get_clip_path(scene_id, clip_plan.clip_id)
            frame_dir = clip_mgr.get_frame_dir(scene_id)

            record = ClipRecord(
                clip_id=clip_plan.clip_id,
                scene_id=scene_id,
                clip_index=clip_plan.clip_index,
                duration=clip_plan.duration,
                video_path=str(clip_path),
                prompt_used=grok_prompt_text[:1000],
                status="generating",
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            clip_mgr.register_clip(record)

            result = generator.generate_clip(
                prompt_text=grok_prompt_text,
                output_path=clip_path,
                reference_frames=None,
                clip_duration=clip_plan.duration,
            )

            if result.success:
                extracted = extract_key_frames(clip_path, output_dir=frame_dir)
                last_frames = [str(f) for f in extracted if Path(f).exists()]

                record.status = "done"
                record.video_path = result.video_path or str(clip_path)
                record.frame_path = ",".join(last_frames)
                record.summary = result.summary or f"Scene {scene_id}"
                clip_mgr.register_clip(record)

                _set_scene_status(scene_id, "done", record.video_path)
                _log(f"✅ Scene {scene_id} regenerated in {result.generation_time:.0f}s")
            else:
                record.status = "failed"
                record.error = result.error
                clip_mgr.register_clip(record)
                _set_scene_status(scene_id, "failed")
                _log(f"❌ Scene {scene_id} regeneration failed: {result.error}", "error")

        generator.stop_browser()
        _set_state(status="completed", finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))

    except Exception as exc:
        _log(f"Single-scene error: {exc}", "error")
        _set_state(status="failed", error=str(exc), finished_at=time.strftime("%Y-%m-%dT%H:%M:%S"))
        _set_scene_status(scene_id, "failed")


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(title="AI Video Generator", version="1.0.0")

# Mount static files
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── Frontend ─────────────────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
async def serve_ui():
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return JSONResponse({"error": "Frontend not found"}, status_code=404)
    return FileResponse(str(index))


# ── Video streaming ───────────────────────────────────────────────────────────

@app.get("/api/video/final")
async def serve_final_video():
    """Stream the generated final video (temp or saved)."""
    # Prefer the permanently saved version if it exists
    for candidate in (SAVED_FINAL_VIDEO, TEMP_FINAL_VIDEO):
        if candidate.exists() and candidate.stat().st_size > 0:
            return FileResponse(
                str(candidate),
                media_type="video/mp4",
                headers={"Accept-Ranges": "bytes"},
            )
    raise HTTPException(status_code=404, detail="Final video not yet generated")


@app.get("/api/video/scene/{scene_id}")
async def serve_scene_video(scene_id: int):
    """Stream the clip video for a specific scene."""
    with _state_lock:
        scene_info = _state["scenes"].get(str(scene_id), {})
    clip_path_str = scene_info.get("clip_path", "")
    if clip_path_str:
        clip_path = Path(clip_path_str)
        if clip_path.exists() and clip_path.stat().st_size > 0:
            return FileResponse(
                str(clip_path),
                media_type="video/mp4",
                headers={"Accept-Ranges": "bytes"},
            )
    raise HTTPException(status_code=404, detail=f"No video available for scene {scene_id}")


# ── Save final video ──────────────────────────────────────────────────────────

@app.post("/api/save")
async def save_final_video():
    """
    Save the final video permanently.

    Copies the temp merged video to the permanent output path and marks it saved.
    """
    if not TEMP_FINAL_VIDEO.exists() or TEMP_FINAL_VIDEO.stat().st_size == 0:
        # Check if already saved
        if SAVED_FINAL_VIDEO.exists() and SAVED_FINAL_VIDEO.stat().st_size > 0:
            return {"saved": True, "path": str(SAVED_FINAL_VIDEO.relative_to(PROJECT_ROOT))}
        raise HTTPException(status_code=404, detail="No final video ready to save")

    SAVED_FINAL_VIDEO.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(str(TEMP_FINAL_VIDEO), str(SAVED_FINAL_VIDEO))
    # Remove temp copy
    try:
        TEMP_FINAL_VIDEO.unlink()
    except Exception:
        pass
    _set_state(final_video_saved=True, final_video_ready=True)
    _log(f"💾 Final video saved to {SAVED_FINAL_VIDEO.relative_to(PROJECT_ROOT)}")
    return {"saved": True, "path": str(SAVED_FINAL_VIDEO.relative_to(PROJECT_ROOT))}


# ── Prompt / scenes ───────────────────────────────────────────────────────────

@app.get("/api/prompt")
async def get_prompt():
    """Return all scenes from the current prompt file."""
    return {"scenes": _load_scenes()}


@app.post("/api/prompt", status_code=200)
async def save_prompt(body: PromptModel):
    """Replace all scenes in the prompt file."""
    scenes = [s.model_dump() for s in body.scenes]
    # Assign a new scene_id to any scene that has scene_id == 0
    for i, s in enumerate(scenes):
        if s.get("scene_id", 0) == 0:
            s["scene_id"] = i + 1
    _save_scenes(scenes)
    return {"saved": len(scenes), "scenes": scenes}


@app.post("/api/scenes", status_code=201)
async def add_scene(scene: SceneModel):
    """Append a new scene to the prompt file."""
    scenes = _load_scenes()
    data = scene.model_dump()
    data["scene_id"] = _next_scene_id(scenes)
    scenes.append(data)
    _save_scenes(scenes)
    return data


@app.get("/api/scenes/{scene_id}")
async def get_scene(scene_id: int):
    """Get a single scene by ID."""
    scenes = _load_scenes()
    for s in scenes:
        if s.get("scene_id") == scene_id:
            return s
    raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")


@app.put("/api/scenes/{scene_id}")
async def update_scene(scene_id: int, scene: SceneModel):
    """Update (replace) a single scene by ID."""
    scenes = _load_scenes()
    idx = next((i for i, s in enumerate(scenes) if s.get("scene_id") == scene_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")
    data = scene.model_dump()
    data["scene_id"] = scene_id
    scenes[idx] = data
    _save_scenes(scenes)
    return data


@app.delete("/api/scenes/{scene_id}", status_code=200)
async def delete_scene(scene_id: int):
    """Delete a scene by ID."""
    scenes = _load_scenes()
    new_scenes = [s for s in scenes if s.get("scene_id") != scene_id]
    if len(new_scenes) == len(scenes):
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")
    _save_scenes(new_scenes)
    return {"deleted": scene_id, "remaining": len(new_scenes)}


# ── Generation ────────────────────────────────────────────────────────────────

@app.post("/api/generate")
async def generate_all(body: GenerateRequest = GenerateRequest()):
    """Start the full video generation pipeline in the background."""
    global _pipeline_thread
    with _state_lock:
        if _state["status"] == "running":
            return JSONResponse({"error": "Pipeline is already running"}, status_code=409)

    _set_state(log=[], scenes={}, final_video_ready=False)
    _pipeline_thread = threading.Thread(
        target=_run_full_pipeline, args=(body,), daemon=True
    )
    _pipeline_thread.start()
    return {"started": True, "message": "Full pipeline started in background"}


@app.post("/api/generate/{scene_id}")
async def generate_scene(scene_id: int, body: GenerateRequest = GenerateRequest()):
    """Regenerate a single scene in the background."""
    global _pipeline_thread
    with _state_lock:
        if _state["status"] == "running":
            return JSONResponse({"error": "Pipeline is already running"}, status_code=409)

    scenes = _load_scenes()
    if not any(s.get("scene_id") == scene_id for s in scenes):
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")

    _pipeline_thread = threading.Thread(
        target=_run_single_scene, args=(scene_id, body), daemon=True
    )
    _pipeline_thread.start()
    return {"started": True, "scene_id": scene_id, "message": f"Scene {scene_id} generation started"}


# ── Status ────────────────────────────────────────────────────────────────────

@app.get("/api/status")
async def get_status():
    """Return the current pipeline state."""
    with _state_lock:
        st = dict(_state)
    # Augment with live file existence checks
    st["final_video_ready"] = (
        (TEMP_FINAL_VIDEO.exists() and TEMP_FINAL_VIDEO.stat().st_size > 0)
        or (SAVED_FINAL_VIDEO.exists() and SAVED_FINAL_VIDEO.stat().st_size > 0)
    )
    st["final_video_saved"] = (
        SAVED_FINAL_VIDEO.exists() and SAVED_FINAL_VIDEO.stat().st_size > 0
    )
    # Update per-scene has_video flags based on current file system
    for sid_str, info in st["scenes"].items():
        cp = info.get("clip_path", "")
        info["has_video"] = bool(cp and Path(cp).exists() and Path(cp).stat().st_size > 0)
    return st


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("api:app", host="0.0.0.0", port=8000, reload=False)
