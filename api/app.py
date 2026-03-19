"""FastAPI app exposing scene CRUD and pipeline job endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from api.schemas import (
    JobOut,
    PromptToVideoIn,
    RegenerateSceneIn,
    SceneIn,
    SceneUpdateIn,
    StartPipelineIn,
)
from api.services.job_store import JobStore
from api.services.pipeline_service import PipelineService
from api.services.scene_service import SceneService
from pipeline.config import PROJECT_ROOT


app = FastAPI(title="AI Video Pipeline API", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

scene_service = SceneService(PROJECT_ROOT / "prompt.json")
job_store = JobStore(PROJECT_ROOT / "data")
pipeline_service = PipelineService()

web_dir = PROJECT_ROOT / "web"
if web_dir.exists():
    app.mount("/web", StaticFiles(directory=str(web_dir)), name="web")


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "project_root": str(PROJECT_ROOT)}


@app.get("/")
def root() -> FileResponse:
    index_file = PROJECT_ROOT / "web" / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(index_file)


@app.get("/api/scenes")
def list_scenes() -> dict:
    return scene_service.get_all()


@app.get("/api/scenes/{scene_id}")
def get_scene(scene_id: int) -> dict:
    scene = scene_service.get_one(scene_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")
    return scene


@app.post("/api/scenes")
def create_scene(payload: SceneIn) -> dict:
    created = scene_service.create_scene(payload.model_dump())
    return {"scene": created}


@app.put("/api/scenes/{scene_id}")
def update_scene(scene_id: int, payload: SceneUpdateIn) -> dict:
    updated = scene_service.update_scene(scene_id, payload.model_dump(exclude_unset=True))
    if not updated:
        raise HTTPException(status_code=404, detail="Scene not found")
    return {"scene": updated}


@app.delete("/api/scenes/{scene_id}")
def delete_scene(scene_id: int) -> dict:
    deleted = scene_service.delete_scene(scene_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Scene not found")
    return {"deleted": True, "scene_id": scene_id}


@app.post("/api/generate", response_model=JobOut)
def generate_from_prompt(payload: PromptToVideoIn):
    """Create a new scene from the given prompt text and immediately queue a pipeline job."""
    scene_data = {
        "description": payload.prompt,
        "narration": "",
        "negative_prompt": "",
        "reference_image": "",
        "continuous_with_previous": False,
        "animation_instructions": {
            "main_actions": [],
            "camera_effects": [],
            "style": "",
            "emotion_tone": "",
        },
        "audio_guide": {
            "background_music": "",
            "sound_effects": "",
        },
        "end_frame": "",
        "scene_duration_seconds": 7,
    }
    scene_service.create_scene(scene_data)
    job = job_store.create_job(
        "run_pipeline",
        {
            "fresh": False,
            "prompt_path": "prompt.json",
            "headless": payload.headless,
            "profile": payload.profile,
        },
    )
    return job


@app.get("/api/pipeline/status")
def pipeline_status() -> dict:
    return pipeline_service.summarize_progress()


@app.get("/api/pipeline/clips")
def pipeline_clips() -> dict:
    return pipeline_service.get_clips_meta()


@app.post("/api/jobs/run", response_model=JobOut)
def run_pipeline(payload: StartPipelineIn):
    job = job_store.create_job(
        "run_pipeline",
        {
            "fresh": payload.fresh,
            "prompt_path": payload.prompt_path,
            "headless": payload.headless,
            "profile": payload.profile,
        },
    )
    return job


@app.post("/api/jobs/regenerate", response_model=JobOut)
def regenerate_scene(payload: RegenerateSceneIn):
    scene_ids = scene_service.scene_chain_for_regeneration(payload.scene_id)
    if not scene_ids:
        raise HTTPException(status_code=404, detail="Scene not found")

    invalidation = pipeline_service.invalidate_scenes(scene_ids)
    job = job_store.create_job(
        "regenerate_scene",
        {
            "scene_id": payload.scene_id,
            "scene_chain": scene_ids,
            "invalidation": invalidation,
            "fresh": payload.fresh,
            "headless": payload.headless,
            "profile": payload.profile,
        },
    )
    return job


@app.get("/api/jobs")
def list_jobs() -> dict:
    return {"jobs": job_store.list_jobs()}


@app.get("/api/jobs/{job_id}", response_model=JobOut)
def get_job(job_id: str):
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: str) -> dict:
    cancelled = job_store.mark_cancelled(job_id)
    if not cancelled:
        raise HTTPException(status_code=409, detail="Only queued jobs can be cancelled")
    return {"cancelled": True, "job_id": job_id}
