#!/usr/bin/env python3
"""
api.py — FastAPI backend for the cinematic video pipeline.

Provides REST endpoints and WebSocket for:
- Scene management (CRUD)
- Full pipeline generation
- Single scene regeneration
- Real-time progress updates
"""

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Optional, List, Dict, Any
from dataclasses import asdict
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, BackgroundTasks
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Pipeline imports
from pipeline.config import (
    PROJECT_ROOT, get_config, CLIPS_DIR, FRAMES_DIR, OUTPUT_DIR,
    CLIP_DURATION,
)
from pipeline.pipeline_logger import setup_logging
from pipeline.prompt_loader import load_prompt, Scene, Prompt, AnimationInstructions, AudioGuide
from pipeline.scene_scheduler import build_schedule
from pipeline.grok_prompt_builder import build_prompt
from pipeline.chrome_video_generator import ChromeVideoGenerator
from pipeline.video_generator_factory import create_video_generator, get_available_backends
from pipeline.frame_extractor import extract_key_frames, check_ffmpeg
from pipeline.clip_manager import ClipManager, ClipRecord
from pipeline.video_merger import merge_clips
from pipeline.resume_manager import ResumeManager
from pipeline.account_manager import AccountManager

# ── Logging ──────────────────────────────────────────────────────────────────
setup_logging(log_file=PROJECT_ROOT / "api.log", level="INFO")
logger = logging.getLogger("api")

# ── Global state ─────────────────────────────────────────────────────────────
generator: Optional[ChromeVideoGenerator] = None
generation_task: Optional[asyncio.Task] = None
progress_connections: List[WebSocket] = []
current_progress: Dict[str, Any] = {
    "status": "idle",
    "current_scene": None,
    "completed_scenes": [],
    "failed_scenes": [],
    "total_scenes": 0,
    "message": "",
}


# ── Pydantic Models ──────────────────────────────────────────────────────────
class AnimationInstructionsModel(BaseModel):
    main_actions: List[str] = Field(default_factory=list)
    camera_effects: List[str] = Field(default_factory=list)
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


class PromptModel(BaseModel):
    scenes: List[SceneModel]
    scene_duration_seconds: int = 7


class GenerateRequest(BaseModel):
    scene_ids: Optional[List[int]] = None  # None = all scenes
    fresh: bool = False
    backend: Optional[str] = None  # "chrome", "g4f", "veo3", or None for config default


class SceneUpdateRequest(BaseModel):
    description: Optional[str] = None
    narration: Optional[str] = None
    negative_prompt: Optional[str] = None
    continuous_with_previous: Optional[bool] = None
    animation_instructions: Optional[AnimationInstructionsModel] = None
    audio_guide: Optional[AudioGuideModel] = None


# ── Helper Functions ─────────────────────────────────────────────────────────
def get_prompt_path() -> Path:
    return PROJECT_ROOT / "prompt.json"


def load_current_prompt() -> List[dict]:
    """Load prompt.json and return raw scene data."""
    path = get_prompt_path()
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return data
    return data.get("scenes", [])


def save_prompt(scenes: List[dict]):
    """Save scenes to prompt.json."""
    path = get_prompt_path()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(scenes, f, indent=2, ensure_ascii=False)


async def broadcast_progress(data: dict):
    """Send progress update to all connected WebSocket clients."""
    global current_progress
    current_progress.update(data)
    disconnected = []
    for ws in progress_connections:
        try:
            await ws.send_json(data)
        except Exception:
            disconnected.append(ws)
    for ws in disconnected:
        progress_connections.remove(ws)


def scene_to_dataclass(scene_data: dict) -> Scene:
    """Convert dict to Scene dataclass."""
    anim = scene_data.get("animation_instructions", {})
    audio = scene_data.get("audio_guide", {})
    return Scene(
        scene_id=scene_data.get("scene_id", 1),
        description=scene_data.get("description", ""),
        narration=scene_data.get("narration", ""),
        negative_prompt=scene_data.get("negative_prompt", ""),
        reference_image=scene_data.get("reference_image", ""),
        continuous_with_previous=scene_data.get("continuous_with_previous", False),
        animation_instructions=AnimationInstructions(
            main_actions=anim.get("main_actions", []),
            camera_effects=anim.get("camera_effects", []),
            style=anim.get("style", ""),
            emotion_tone=anim.get("emotion_tone", ""),
        ) if anim else None,
        audio_guide=AudioGuide(
            background_music=audio.get("background_music", ""),
            sound_effects=audio.get("sound_effects", ""),
        ) if audio else None,
    )


# ── Background Generation Task ───────────────────────────────────────────────
async def run_generation(scene_ids: Optional[List[int]] = None, fresh: bool = False, backend: Optional[str] = None):
    """Run the video generation pipeline in the background."""
    global generator, current_progress

    config = get_config()
    backend = backend or config.get("video_backend", "chrome")
    scenes_data = load_current_prompt()

    if not scenes_data:
        await broadcast_progress({
            "status": "error",
            "message": "No scenes found in prompt.json",
        })
        return

    # Filter scenes if specific IDs requested
    if scene_ids:
        scenes_data = [s for s in scenes_data if s.get("scene_id") in scene_ids]

    if not scenes_data:
        await broadcast_progress({
            "status": "error",
            "message": "No matching scenes found",
        })
        return

    # Build Prompt object
    scenes = [scene_to_dataclass(s) for s in scenes_data]
    prompt = Prompt(
        scenes=scenes,
        scene_duration_seconds=config.get("clip_duration", CLIP_DURATION),
    )

    schedule = build_schedule(prompt, clip_duration=config.get("clip_duration", CLIP_DURATION))

    await broadcast_progress({
        "status": "starting",
        "total_scenes": len(scenes),
        "completed_scenes": [],
        "failed_scenes": [],
        "message": f"Starting generation of {len(scenes)} scenes...",
    })

    # Initialize managers
    clip_mgr = ClipManager(CLIPS_DIR)
    resume_mgr = ResumeManager(PROJECT_ROOT / "data")
    account_mgr = AccountManager(PROJECT_ROOT / "credentials")

    # Resume handling
    completed_clips: set = set()
    if not fresh:
        completed_clips = clip_mgr.get_completed_clip_ids()

    state = resume_mgr.start_new_run(schedule.total_clips)
    if completed_clips:
        state.completed_clips = list(completed_clips)

    # Initialize generator
    logger.info("Using video backend: %s", backend)
    generator = create_video_generator(
        backend=backend,
        download_dir=str(CLIPS_DIR),
    )

    try:
        # Run browser operations in thread pool
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, generator.start_browser)

        # Apply account cookies if available
        current_account = account_mgr.get_current_account()
        if current_account and current_account.cookies:
            await loop.run_in_executor(
                None, generator.apply_account_cookies, current_account.cookies
            )

        previous_summary = ""
        last_frame_paths: List[str] = []
        completed_scene_ids = []
        failed_scene_ids = []

        for scene_plan in schedule.scene_plans:
            scene = scene_plan.scene

            await broadcast_progress({
                "status": "generating",
                "current_scene": scene.scene_id,
                "completed_scenes": completed_scene_ids.copy(),
                "failed_scenes": failed_scene_ids.copy(),
                "message": f"Generating scene {scene.scene_id}: {scene.description[:50]}...",
            })

            for clip_plan in scene_plan.clips:
                clip_id = clip_plan.clip_id

                # Skip if already done
                if clip_id in completed_clips:
                    existing_clip = clip_mgr.get_clip(clip_id)
                    if existing_clip and existing_clip.frame_path:
                        paths = [p.strip() for p in existing_clip.frame_path.split(",") if p.strip()]
                        last_frame_paths = [p for p in paths if Path(p).exists()][-1:]
                        previous_summary = existing_clip.summary or ""
                    continue

                # Determine continuity
                is_continuation = clip_plan.clip_index > 0
                use_ref = (scene.continuous_with_previous or is_continuation) and bool(last_frame_paths)
                has_reference_frame = use_ref and any(Path(p).exists() for p in last_frame_paths)
                ref_frames = [p for p in last_frame_paths if Path(p).exists()][-1:] if has_reference_frame else []

                # Build prompt
                grok_prompt = build_prompt(
                    prompt=prompt,
                    scene=scene,
                    clip=clip_plan,
                    previous_clip_summary=previous_summary,
                    has_reference_frame=has_reference_frame,
                )

                clip_path = clip_mgr.get_clip_path(scene.scene_id, clip_id)
                frame_dir = clip_mgr.get_frame_dir(scene.scene_id)

                record = ClipRecord(
                    clip_id=clip_id,
                    scene_id=scene.scene_id,
                    clip_index=clip_plan.clip_index,
                    duration=clip_plan.duration,
                    video_path=str(clip_path),
                    prompt_used=grok_prompt[:1000],
                    status="generating",
                    timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                )
                clip_mgr.register_clip(record)

                # Generate clip (in thread pool)
                result = await loop.run_in_executor(
                    None,
                    lambda: generator.generate_clip(
                        prompt_text=grok_prompt,
                        output_path=clip_path,
                        reference_frames=ref_frames if ref_frames else None,
                        clip_duration=clip_plan.duration,
                    )
                )

                if result.success:
                    # Extract frames
                    extracted = await loop.run_in_executor(
                        None, extract_key_frames, clip_path, frame_dir
                    )
                    last_frame_paths = [str(f) for f in extracted if Path(f).exists()][-1:]
                    previous_summary = result.summary or f"Clip of scene {scene.scene_id}"

                    record.status = "done"
                    record.video_path = result.video_path or str(clip_path)
                    record.frame_path = ",".join(last_frame_paths)
                    record.summary = previous_summary
                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_completed(clip_id)
                else:
                    record.status = "failed"
                    record.error = result.error
                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_failed(clip_id, result.error)
                    failed_scene_ids.append(scene.scene_id)

                    await broadcast_progress({
                        "status": "generating",
                        "current_scene": scene.scene_id,
                        "completed_scenes": completed_scene_ids.copy(),
                        "failed_scenes": failed_scene_ids.copy(),
                        "message": f"Failed scene {scene.scene_id}: {result.error}",
                    })

            if scene.scene_id not in failed_scene_ids:
                completed_scene_ids.append(scene.scene_id)

        # Merge clips
        await broadcast_progress({
            "status": "merging",
            "completed_scenes": completed_scene_ids,
            "failed_scenes": failed_scene_ids,
            "message": "Merging clips into final video...",
        })

        clip_paths = clip_mgr.get_all_completed_paths()
        output_path = None
        if clip_paths:
            output_path = PROJECT_ROOT / config.get("output_path", "output/final_video.mp4")
            await loop.run_in_executor(
                None,
                lambda: merge_clips(
                    clip_paths=clip_paths,
                    output_path=output_path,
                    resolution=config.get("resolution", "1920x1080"),
                    fps=config.get("fps", 30),
                )
            )

        resume_mgr.mark_completed()

        await broadcast_progress({
            "status": "completed",
            "completed_scenes": completed_scene_ids,
            "failed_scenes": failed_scene_ids,
            "output_path": str(output_path) if output_path else None,
            "message": f"Generation complete! {len(completed_scene_ids)} scenes generated.",
        })

    except asyncio.CancelledError:
        await broadcast_progress({
            "status": "cancelled",
            "message": "Generation cancelled by user",
        })
    except Exception as e:
        logger.exception("Generation error: %s", e)
        await broadcast_progress({
            "status": "error",
            "message": f"Error: {str(e)}",
        })
    finally:
        if generator:
            await asyncio.get_event_loop().run_in_executor(None, generator.stop_browser)
            generator = None


# ── App Lifecycle ────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    """App startup and shutdown."""
    logger.info("API starting up...")

    # Ensure dirs exist
    CLIPS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (PROJECT_ROOT / "static").mkdir(exist_ok=True)

    yield

    # Cleanup
    global generator
    if generator:
        generator.stop_browser()
    logger.info("API shutting down...")


# ── FastAPI App ──────────────────────────────────────────────────────────────
app = FastAPI(
    title="SortsMaker Video Pipeline API",
    description="API for cinematic video generation with scene management",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Routes: Scene Management ─────────────────────────────────────────────────
@app.get("/api/scenes", response_model=List[SceneModel])
async def get_scenes():
    """Get all scenes from prompt.json."""
    scenes = load_current_prompt()
    return scenes


@app.post("/api/scenes", response_model=SceneModel)
async def create_scene(scene: SceneModel):
    """Create a new scene."""
    scenes = load_current_prompt()

    # Auto-assign scene_id if not provided or duplicate
    existing_ids = {s.get("scene_id") for s in scenes}
    if scene.scene_id in existing_ids:
        scene.scene_id = max(existing_ids) + 1 if existing_ids else 1

    scene_dict = scene.model_dump()
    scenes.append(scene_dict)
    save_prompt(scenes)
    return scene_dict


@app.get("/api/scenes/{scene_id}", response_model=SceneModel)
async def get_scene(scene_id: int):
    """Get a specific scene."""
    scenes = load_current_prompt()
    for s in scenes:
        if s.get("scene_id") == scene_id:
            return s
    raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")


@app.put("/api/scenes/{scene_id}", response_model=SceneModel)
async def update_scene(scene_id: int, update: SceneUpdateRequest):
    """Update a specific scene."""
    scenes = load_current_prompt()
    for i, s in enumerate(scenes):
        if s.get("scene_id") == scene_id:
            update_data = update.model_dump(exclude_unset=True)
            # Convert nested models to dicts
            if "animation_instructions" in update_data and update_data["animation_instructions"]:
                update_data["animation_instructions"] = dict(update_data["animation_instructions"])
            if "audio_guide" in update_data and update_data["audio_guide"]:
                update_data["audio_guide"] = dict(update_data["audio_guide"])
            scenes[i].update(update_data)
            save_prompt(scenes)
            return scenes[i]
    raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")


@app.delete("/api/scenes/{scene_id}")
async def delete_scene(scene_id: int):
    """Delete a specific scene."""
    scenes = load_current_prompt()
    new_scenes = [s for s in scenes if s.get("scene_id") != scene_id]
    if len(new_scenes) == len(scenes):
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")
    save_prompt(new_scenes)
    return {"message": f"Scene {scene_id} deleted"}


@app.post("/api/scenes/reorder")
async def reorder_scenes(scene_ids: List[int]):
    """Reorder scenes by providing new order of scene_ids."""
    scenes = load_current_prompt()
    scene_map = {s.get("scene_id"): s for s in scenes}

    reordered = []
    for sid in scene_ids:
        if sid in scene_map:
            reordered.append(scene_map[sid])

    # Add any scenes not in the reorder list at the end
    for s in scenes:
        if s not in reordered:
            reordered.append(s)

    save_prompt(reordered)
    return {"message": "Scenes reordered", "order": [s.get("scene_id") for s in reordered]}


# ── Routes: Prompt Import/Export ─────────────────────────────────────────────
@app.post("/api/prompt/import")
async def import_prompt(prompt: PromptModel):
    """Import a full prompt (replace all scenes)."""
    scenes = [s.model_dump() for s in prompt.scenes]
    save_prompt(scenes)
    return {"message": f"Imported {len(scenes)} scenes"}


@app.get("/api/prompt/export")
async def export_prompt():
    """Export the current prompt."""
    scenes = load_current_prompt()
    return {"scenes": scenes}


# ── Routes: Generation ───────────────────────────────────────────────────────
@app.post("/api/generate")
async def start_generation(request: GenerateRequest, background_tasks: BackgroundTasks):
    """Start video generation for all or specific scenes."""
    global generation_task

    if generation_task and not generation_task.done():
        raise HTTPException(status_code=409, detail="Generation already in progress")

    # Check ffmpeg
    if not check_ffmpeg():
        raise HTTPException(status_code=500, detail="ffmpeg not found - please install it")

    generation_task = asyncio.create_task(
        run_generation(scene_ids=request.scene_ids, fresh=request.fresh, backend=request.backend)
    )

    return {"message": "Generation started", "scene_ids": request.scene_ids or "all", "backend": request.backend or "config default"}


@app.post("/api/generate/scene/{scene_id}")
async def regenerate_scene(scene_id: int, fresh: bool = True):
    """Regenerate a single scene."""
    global generation_task

    if generation_task and not generation_task.done():
        raise HTTPException(status_code=409, detail="Generation already in progress")

    scenes = load_current_prompt()
    if not any(s.get("scene_id") == scene_id for s in scenes):
        raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")

    generation_task = asyncio.create_task(
        run_generation(scene_ids=[scene_id], fresh=fresh)
    )

    return {"message": f"Regenerating scene {scene_id}"}


@app.post("/api/generate/stop")
async def stop_generation():
    """Stop the current generation."""
    global generation_task, generator

    if generation_task and not generation_task.done():
        generation_task.cancel()
        if generator:
            generator.stop_browser()
            generator = None
        return {"message": "Generation stopped"}

    return {"message": "No generation in progress"}


@app.get("/api/generate/status")
async def get_generation_status():
    """Get the current generation status."""
    return current_progress


@app.get("/api/backends")
async def list_backends():
    """List available video generation backends."""
    config = get_config()
    backends = get_available_backends()
    return {
        "backends": backends,
        "current": config.get("video_backend", "chrome"),
    }


# ── Routes: Output Files ─────────────────────────────────────────────────────
@app.get("/api/clips")
async def list_clips():
    """List all generated clips."""
    clips = []
    if CLIPS_DIR.exists():
        for scene_dir in sorted(CLIPS_DIR.iterdir()):
            if scene_dir.is_dir() and scene_dir.name.startswith("scene"):
                for clip_file in sorted(scene_dir.glob("*.mp4")):
                    clips.append({
                        "scene": scene_dir.name,
                        "filename": clip_file.name,
                        "path": str(clip_file),
                        "size": clip_file.stat().st_size,
                    })
    return clips


@app.get("/api/output")
async def get_output():
    """Get the final output video info."""
    config = get_config()
    output_path = PROJECT_ROOT / config.get("output_path", "output/final_video.mp4")

    if output_path.exists():
        return {
            "exists": True,
            "path": str(output_path),
            "size": output_path.stat().st_size,
            "modified": output_path.stat().st_mtime,
        }
    return {"exists": False}


# ── WebSocket: Progress Updates ──────────────────────────────────────────────
@app.websocket("/ws/progress")
async def websocket_progress(websocket: WebSocket):
    """WebSocket endpoint for real-time progress updates."""
    await websocket.accept()
    progress_connections.append(websocket)

    # Send current status immediately
    await websocket.send_json(current_progress)

    try:
        while True:
            # Keep connection alive, handle any incoming messages
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        if websocket in progress_connections:
            progress_connections.remove(websocket)


# ── Static Files & Frontend ──────────────────────────────────────────────────
@app.get("/")
async def serve_frontend():
    """Serve the frontend."""
    static_path = PROJECT_ROOT / "static" / "index.html"
    if static_path.exists():
        return FileResponse(static_path)
    raise HTTPException(status_code=404, detail="Frontend not found")


# Mount static files
static_dir = PROJECT_ROOT / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


# ── Main ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
