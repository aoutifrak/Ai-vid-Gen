#!/usr/bin/env python3
"""
api.py — FastAPI server that exposes the video-generation pipeline as a REST API
and serves the frontend web interface.

Endpoints
---------
GET  /                             Serve frontend UI
GET  /api/scenes                   List scenes from prompt.json
POST /api/scenes                   Replace all scenes (bulk create)
PUT  /api/scenes/{scene_id}        Update a single scene
DELETE /api/scenes/{scene_id}      Delete a single scene
POST /api/scenes/reorder           Reorder scenes (pass list of scene_ids)

POST /api/pipeline/run             Run the full pipeline
POST /api/pipeline/stop            Stop a running pipeline
POST /api/pipeline/generate-scene/{scene_id}  Regenerate one scene's clip
GET  /api/pipeline/status          Current pipeline status + log tail

GET  /api/clips                    List generated clips
GET  /api/clips/{scene_id}         Download the clip for a scene

Usage
-----
    python api.py                   # starts on http://0.0.0.0:8000
    python api.py --port 5000
"""

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Bootstrap path so pipeline imports work when cwd != project root
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

try:
    from fastapi import FastAPI, HTTPException, BackgroundTasks
    from fastapi.responses import FileResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel
    import uvicorn
except ImportError as exc:
    print(
        f"Missing dependency: {exc}\n"
        "Install with:  pip install fastapi uvicorn[standard]"
    )
    sys.exit(1)

from contextlib import asynccontextmanager

from pipeline.config import get_config, CLIPS_DIR, OUTPUT_DIR
from pipeline.prompt_loader import load_prompt

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("api")

# Serve frontend static files if the directory exists
FRONTEND_DIR = PROJECT_ROOT / "frontend"
FRONTEND_DIR.mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(application: FastAPI):
    """Mount static files on startup."""
    if FRONTEND_DIR.exists():
        try:
            application.mount(
                "/static",
                StaticFiles(directory=str(FRONTEND_DIR)),
                name="static",
            )
        except Exception:
            pass
    yield


app = FastAPI(title="AI Video Generator API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

PROMPT_FILE = PROJECT_ROOT / "prompt.json"

# ---------------------------------------------------------------------------
# Pipeline state (single-run model — one pipeline at a time)
# ---------------------------------------------------------------------------
_pipeline_state: Dict[str, Any] = {
    "status": "idle",          # idle | running | stopping | done | error
    "progress": 0,
    "total": 0,
    "current_scene": None,
    "log": [],
    "error": None,
    "started_at": None,
    "finished_at": None,
}
_pipeline_thread: Optional[threading.Thread] = None
_pipeline_lock = threading.Lock()
_stop_event = threading.Event()

MAX_LOG_LINES = 200


def _append_log(msg: str):
    ts = time.strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    _pipeline_state["log"].append(line)
    if len(_pipeline_state["log"]) > MAX_LOG_LINES:
        _pipeline_state["log"] = _pipeline_state["log"][-MAX_LOG_LINES:]
    logger.info(msg)


# ---------------------------------------------------------------------------
# Pydantic models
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
    continuous_with_previous: bool = False
    animation_instructions: Optional[AnimationInstructionsModel] = None
    audio_guide: Optional[AudioGuideModel] = None
    scene_duration_seconds: int = 7


class BulkScenesModel(BaseModel):
    scenes: List[SceneModel]


class ReorderModel(BaseModel):
    scene_ids: List[int]


# ---------------------------------------------------------------------------
# Helper: read / write prompt.json
# ---------------------------------------------------------------------------

def _read_scenes() -> List[dict]:
    if not PROMPT_FILE.exists():
        return []
    with open(PROMPT_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("scenes", [])
    return []


def _write_scenes(scenes: List[dict]):
    with open(PROMPT_FILE, "w", encoding="utf-8") as f:
        json.dump(scenes, f, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Routes — Frontend
# ---------------------------------------------------------------------------

@app.get("/", include_in_schema=False)
async def serve_frontend():
    index = FRONTEND_DIR / "index.html"
    if index.exists():
        return FileResponse(str(index))
    return JSONResponse({"message": "AI Video Generator API — visit /docs for API reference"})


# ---------------------------------------------------------------------------
# Routes — Scene management
# ---------------------------------------------------------------------------

@app.get("/api/scenes", summary="List all scenes")
async def list_scenes():
    return {"scenes": _read_scenes()}


@app.post("/api/scenes", summary="Replace all scenes (bulk create/import)")
async def create_scenes(body: BulkScenesModel):
    scenes = [s.model_dump(exclude_none=True) for s in body.scenes]
    # Re-number scene_id sequentially if user didn't set them
    for i, s in enumerate(scenes, start=1):
        if s.get("scene_id", 0) == 0:
            s["scene_id"] = i
    _write_scenes(scenes)
    return {"scenes": scenes, "count": len(scenes)}


@app.put("/api/scenes/{scene_id}", summary="Update a single scene")
async def update_scene(scene_id: int, body: SceneModel):
    scenes = _read_scenes()
    idx = next((i for i, s in enumerate(scenes) if s.get("scene_id") == scene_id), None)
    if idx is None:
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")
    updated = body.model_dump(exclude_none=True)
    updated["scene_id"] = scene_id
    scenes[idx] = updated
    _write_scenes(scenes)
    return updated


@app.delete("/api/scenes/{scene_id}", summary="Delete a scene")
async def delete_scene(scene_id: int):
    scenes = _read_scenes()
    new_scenes = [s for s in scenes if s.get("scene_id") != scene_id]
    if len(new_scenes) == len(scenes):
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")
    _write_scenes(new_scenes)
    return {"deleted": scene_id, "remaining": len(new_scenes)}


@app.post("/api/scenes/reorder", summary="Reorder scenes by list of scene_ids")
async def reorder_scenes(body: ReorderModel):
    scenes = _read_scenes()
    by_id = {s.get("scene_id"): s for s in scenes}
    ordered = []
    for new_idx, sid in enumerate(body.scene_ids, start=1):
        s = by_id.get(sid)
        if s is None:
            raise HTTPException(status_code=404, detail=f"Scene {sid} not found")
        s = dict(s)
        s["scene_id"] = new_idx
        ordered.append(s)
    _write_scenes(ordered)
    return {"scenes": ordered}


# ---------------------------------------------------------------------------
# Routes — Pipeline control
# ---------------------------------------------------------------------------

def _run_pipeline_thread(fresh: bool = False, scene_id: Optional[int] = None):
    """Worker that runs inside a background thread."""
    global _pipeline_state

    try:
        # Late imports — keeps the API server startable even when optional
        # pipeline dependencies (playwright, ffmpeg-python, etc.) are absent.
        from pipeline.config import get_config, CLIPS_DIR, FRAMES_DIR  # FRAMES_DIR not at module level
        from pipeline.scene_scheduler import build_schedule
        from pipeline.grok_prompt_builder import build_prompt as _bp
        from pipeline.chrome_video_generator import ChromeVideoGenerator
        from pipeline.frame_extractor import extract_key_frames
        from pipeline.clip_manager import ClipManager, ClipRecord
        from pipeline.resume_manager import ResumeManager
        from pipeline.account_manager import AccountManager
        from pipeline.video_merger import merge_clips

        config = get_config()

        _append_log("Loading scenes from prompt.json ...")
        prompt = load_prompt(PROMPT_FILE)
        if not prompt.scenes:
            raise RuntimeError("No scenes found in prompt.json")

        # Filter to single scene if scene_id is provided
        if scene_id is not None:
            prompt.scenes = [s for s in prompt.scenes if s.scene_id == scene_id]
            if not prompt.scenes:
                raise RuntimeError(f"Scene {scene_id} not found")
            _append_log(f"Regenerating scene {scene_id} only ...")
        else:
            _append_log(f"Pipeline starting: {len(prompt.scenes)} scenes ...")

        _pipeline_state["total"] = len(prompt.scenes)
        _pipeline_state["progress"] = 0

        clip_duration = config.get("clip_duration", 7)
        schedule = build_schedule(prompt, clip_duration=clip_duration)

        clip_mgr = ClipManager(CLIPS_DIR)
        account_mgr = AccountManager(PROJECT_ROOT / "credentials")

        generator = ChromeVideoGenerator(
            profile_name=config.get("chrome_profile", "grok_default"),
            headless=config.get("chrome_headless", True),
            grok_url=config.get("grok_url", "https://grok.com"),
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=str(CLIPS_DIR),
            cdp_host=config.get("cdp_host", "127.0.0.1"),
            cdp_port=config.get("cdp_port", 9222),
            docker_chrome=config.get("docker_chrome", False),
        )

        _append_log("Starting browser ...")
        generator.start_browser()

        current_account = account_mgr.get_current_account()
        if current_account and current_account.cookies:
            generator.apply_account_cookies(current_account.cookies)
            _append_log(f"Using saved account: {current_account.name}")

        previous_summary = ""
        last_frame_paths: List[str] = []

        for scene_plan in schedule.scene_plans:
            if _stop_event.is_set():
                _append_log("Stop requested — aborting.")
                break

            scene = scene_plan.scene
            _pipeline_state["current_scene"] = scene.scene_id
            _append_log(f"Scene {scene.scene_id}: {scene.description[:80]} ...")

            for clip_plan in scene_plan.clips:
                if _stop_event.is_set():
                    break

                use_ref = (scene.continuous_with_previous or clip_plan.clip_index > 0) and bool(last_frame_paths)
                ref_frames: List[str] = []
                if use_ref:
                    valid_ref = [p for p in last_frame_paths if Path(p).exists()]
                    ref_frames = valid_ref[-1:] if valid_ref else []

                grok_prompt = _bp(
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
                    prompt_used=grok_prompt[:1000],
                    status="generating",
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                )
                clip_mgr.register_clip(record)

                result = generator.generate_clip(
                    prompt_text=grok_prompt,
                    output_path=clip_path,
                    reference_frames=ref_frames if ref_frames else None,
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
                    _append_log(f"  ✅ Scene {scene.scene_id} done ({result.generation_time:.0f}s)")
                else:
                    record.status = "failed"
                    record.error = result.error
                    clip_mgr.register_clip(record)
                    _append_log(f"  ❌ Scene {scene.scene_id} failed: {result.error}")

            _pipeline_state["progress"] += 1

        generator.stop_browser()

        if scene_id is None and not _stop_event.is_set():
            # Full pipeline — merge clips
            _append_log("Merging clips into final video ...")
            all_paths = clip_mgr.get_all_completed_paths()
            if all_paths:
                out_path = PROJECT_ROOT / config.get("output_path", "output/final_video.mp4")
                merged = merge_clips(all_paths, output_path=out_path)
                if merged:
                    _append_log(f"🎬 Final video: {merged}")
                else:
                    _append_log("Merge step produced no output")
            else:
                _append_log("No clips to merge")

        _pipeline_state["status"] = "done"
        _pipeline_state["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _append_log("Pipeline finished.")

    except Exception as exc:
        _pipeline_state["status"] = "error"
        _pipeline_state["error"] = str(exc)
        _pipeline_state["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _append_log(f"Pipeline error: {exc}")
        logger.exception("Pipeline thread error")


@app.post("/api/pipeline/run", summary="Run the full pipeline")
async def run_pipeline(fresh: bool = False):
    global _pipeline_thread, _stop_event

    with _pipeline_lock:
        if _pipeline_state["status"] == "running":
            raise HTTPException(status_code=409, detail="Pipeline is already running")

        _stop_event.clear()
        _pipeline_state.update(
            status="running",
            progress=0,
            total=0,
            current_scene=None,
            log=[],
            error=None,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            finished_at=None,
        )

        _pipeline_thread = threading.Thread(
            target=_run_pipeline_thread,
            kwargs={"fresh": fresh},
            daemon=True,
        )
        _pipeline_thread.start()

    return {"status": "started"}


@app.post("/api/pipeline/stop", summary="Stop a running pipeline")
async def stop_pipeline():
    if _pipeline_state["status"] != "running":
        raise HTTPException(status_code=409, detail="Pipeline is not running")
    _stop_event.set()
    _pipeline_state["status"] = "stopping"
    return {"status": "stopping"}


@app.post(
    "/api/pipeline/generate-scene/{scene_id}",
    summary="Regenerate a single scene's video clip",
)
async def generate_scene(scene_id: int):
    global _pipeline_thread, _stop_event

    with _pipeline_lock:
        if _pipeline_state["status"] == "running":
            raise HTTPException(status_code=409, detail="Pipeline is already running")

        _stop_event.clear()
        _pipeline_state.update(
            status="running",
            progress=0,
            total=1,
            current_scene=scene_id,
            log=[],
            error=None,
            started_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            finished_at=None,
        )

        _pipeline_thread = threading.Thread(
            target=_run_pipeline_thread,
            kwargs={"scene_id": scene_id},
            daemon=True,
        )
        _pipeline_thread.start()

    return {"status": "started", "scene_id": scene_id}


@app.get("/api/pipeline/status", summary="Get current pipeline status")
async def pipeline_status():
    return {
        "status": _pipeline_state["status"],
        "progress": _pipeline_state["progress"],
        "total": _pipeline_state["total"],
        "current_scene": _pipeline_state["current_scene"],
        "log": _pipeline_state["log"],
        "error": _pipeline_state["error"],
        "started_at": _pipeline_state["started_at"],
        "finished_at": _pipeline_state["finished_at"],
    }


# ---------------------------------------------------------------------------
# Routes — Clips
# ---------------------------------------------------------------------------

@app.get("/api/clips", summary="List generated video clips")
async def list_clips():
    clips = []
    for f in sorted(CLIPS_DIR.glob("*.mp4")):
        clips.append({
            "name": f.name,
            "size_bytes": f.stat().st_size,
            "url": f"/api/clips/file/{f.name}",
        })
    # Also check output dir
    output_clips = []
    for f in sorted(OUTPUT_DIR.glob("*.mp4")):
        output_clips.append({
            "name": f.name,
            "size_bytes": f.stat().st_size,
            "url": f"/api/clips/output/{f.name}",
        })
    return {"clips": clips, "output": output_clips}


@app.get("/api/clips/file/{filename}", summary="Download a generated clip")
async def download_clip(filename: str):
    path = CLIPS_DIR / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Clip not found")
    return FileResponse(str(path), media_type="video/mp4", filename=filename)


@app.get("/api/clips/output/{filename}", summary="Download a final output video")
async def download_output(filename: str):
    path = OUTPUT_DIR / filename
    if not path.exists() or not path.is_file():
        raise HTTPException(status_code=404, detail="Output not found")
    return FileResponse(str(path), media_type="video/mp4", filename=filename)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="AI Video Generator API Server")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload (dev mode)")
    args = parser.parse_args()

    print(f"Starting API server on http://{args.host}:{args.port}")
    print(f"Frontend:  http://localhost:{args.port}/")
    print(f"API docs:  http://localhost:{args.port}/docs")

    uvicorn.run(
        "api:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
