from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Deque, Optional

from fastapi import FastAPI, HTTPException, Query, UploadFile, File
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

PIPELINE_LOG = ROOT / "pipeline.log"
RUNNER_LOG = DATA_DIR / "api_runner.log"
STATE_FILE = DATA_DIR / "pipeline_state.json"
PROMPT_FILE = ROOT / "prompt.json"
CONFIG_FILE = ROOT / "config.json"
OUTPUT_DIR = ROOT / "output"
CLIPS_DIR = ROOT / "data" / "temp_clips"
REF_IMG_DIR = ROOT / "data" / "reference_images"
REF_IMG_DIR.mkdir(parents=True, exist_ok=True)


class StartRunRequest(BaseModel):
    prompt: str = "prompt.json"
    fresh: bool = False
    profile: Optional[str] = None
    generator: Optional[str] = None


class PromptUpdateRequest(BaseModel):
    content: str


class RegenerateClipRequest(BaseModel):
    scene_id: int
    scene_json: Optional[dict] = None
    profile: Optional[str] = None


class ConfigUpdateRequest(BaseModel):
    key: str
    value: object


@dataclass
class RunnerState:
    process: Optional[subprocess.Popen] = None
    started_at: Optional[float] = None
    command: list[str] = field(default_factory=list)
    log_buffer: Deque[str] = field(default_factory=lambda: deque(maxlen=3000))

    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None


runner = RunnerState()
lock = threading.Lock()

app = FastAPI(title="YT Pipeline API", version="1.0.0")

if WEB_DIR.exists():
    app.mount("/web", StaticFiles(directory=str(WEB_DIR)), name="web")


def _tail_lines(path: Path, lines: int) -> list[str]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        return f.readlines()[-lines:]


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _stream_process_output(proc: subprocess.Popen):
    RUNNER_LOG.parent.mkdir(parents=True, exist_ok=True)
    with RUNNER_LOG.open("a", encoding="utf-8") as out:
        while True:
            line = proc.stdout.readline() if proc.stdout else ""
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.05)
                continue
            with lock:
                runner.log_buffer.append(line.rstrip("\n"))
            out.write(line)
            out.flush()


def _build_command(payload: StartRunRequest) -> list[str]:
    cmd = [sys.executable, "main.py", "--prompt", payload.prompt]
    if payload.fresh:
        cmd.append("--fresh")
    return cmd


def _start_background_process(cmd: list[str]) -> int:
    with lock:
        if runner.running():
            raise HTTPException(status_code=409, detail="Another job is already running")

        proc = subprocess.Popen(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**__import__('os').environ, "DISPLAY": ":1"},
        )
        runner.process = proc
        runner.started_at = time.time()
        runner.command = cmd
        runner.log_buffer.clear()

        t = threading.Thread(target=_stream_process_output, args=(proc,), daemon=True)
        t.start()

        return proc.pid


def _load_prompt_raw() -> tuple[dict | list, list[dict]]:
    raw = _read_json(PROMPT_FILE, None)
    if raw is None:
        raise HTTPException(status_code=404, detail="prompt.json not found")
    if isinstance(raw, list):
        return raw, raw
    if isinstance(raw, dict):
        scenes = raw.get("scenes", [])
        if not isinstance(scenes, list):
            raise HTTPException(status_code=400, detail="Invalid prompt.json: scenes must be a list")
        return raw, scenes
    raise HTTPException(status_code=400, detail="Invalid prompt.json format")


def _save_prompt_raw(raw: dict | list):
    PROMPT_FILE.write_text(json.dumps(raw, ensure_ascii=True, indent=2), encoding="utf-8")


def _list_video_files(directory: Path, limit: int = 30, include_grok_urls: bool = False) -> list[dict]:
    directory.mkdir(parents=True, exist_ok=True)  # Ensure directory exists
    items = sorted(directory.rglob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    results = []
    
    # Load clip metadata for grok URLs if in clips directory
    clip_metadata = {}
    if include_grok_urls and "temp_clips" in str(directory):
        try:
            clips_meta_path = directory / "clips_meta.json"
            if clips_meta_path.exists():
                meta_data = json.loads(clips_meta_path.read_text())
                for clip_rec in meta_data.get("clips", []):
                    clip_id = clip_rec.get("clip_id")
                    if clip_id:
                        clip_metadata[clip_id] = clip_rec
        except Exception:
            pass
    
    for p in items[:limit]:
        st = p.stat()
        rel = p.relative_to(ROOT)
        
        # Try to find grok_url from clip metadata
        grok_url = None
        if include_grok_urls:
            # Extract clip_id from filename (e.g., scene1_clip000.mp4 -> scene1_clip000)
            clip_id = p.stem
            if clip_id in clip_metadata:
                grok_url = clip_metadata[clip_id].get("grok_url", "")
        
        file_obj = {
            "name": p.name,
            "path": str(rel),
            "size_bytes": st.st_size,
            "modified_ts": st.st_mtime,
            "url": grok_url if grok_url else f"/api/file?path={rel.as_posix()}",
            "local_url": f"/api/file?path={rel.as_posix()}",
        }
        results.append(file_obj)
    return results


@app.get("/")
def index():
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(index_file)


@app.get("/api/health")
def health():
    return {"ok": True, "timestamp": time.time()}


@app.get("/api/config")
def get_config():
    return _read_json(CONFIG_FILE, {})


@app.put("/api/config")
def update_config(payload: ConfigUpdateRequest):
    allowed_keys = {
        "tts_enabled", "tts_language", "tts_voice", "grok_narration",
        "clip_duration", "generation_timeout", "max_retries",
        "chrome_profile", "resolution", "fps", "merge_clips",
        "video_generator", "arena_trim_seconds", "arena_auto_create_accounts",
        "arena_cdp_port", "arena_profile", "arena_account_cooldown",
        "arena_recaptcha_provider",
    }
    if payload.key not in allowed_keys:
        raise HTTPException(status_code=400, detail=f"Key '{payload.key}' is not configurable")
    cfg = _read_json(CONFIG_FILE, {})
    cfg[payload.key] = payload.value
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    # Clear config cache so pipeline picks up the change
    try:
        from pipeline.config import _config_cache
        import pipeline.config as _pc
        _pc._config_cache = None
    except Exception:
        pass
    return {"ok": True, "key": payload.key, "value": payload.value}


@app.get("/api/prompt")
def get_prompt():
    if not PROMPT_FILE.exists():
        raise HTTPException(status_code=404, detail="prompt.json not found")
    return {"content": PROMPT_FILE.read_text(encoding="utf-8")}


@app.put("/api/prompt")
def update_prompt(payload: PromptUpdateRequest):
    try:
        json.loads(payload.content)
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {e}")

    PROMPT_FILE.write_text(payload.content, encoding="utf-8")

    # Clear resume state and clip registry so next run regenerates everything
    for stale in [
        STATE_FILE,
        DATA_DIR / "clips" / "clip_registry.json",
    ]:
        if stale.exists():
            stale.unlink()

    # Clear all temp clips
    import shutil
    if CLIPS_DIR.exists():
        for child in CLIPS_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            elif child.name != "clips_meta.json":
                child.unlink()

    return {"ok": True}


@app.post("/api/run/start")
def start_run(payload: StartRunRequest):
    cmd = _build_command(payload)
    pid = _start_background_process(cmd)
    return {"ok": True, "pid": pid, "command": cmd}


@app.get("/api/scene/{scene_id}")
def get_scene_part(scene_id: int):
    _, scenes = _load_prompt_raw()
    for scene in scenes:
        if int(scene.get("scene_id", -1)) == scene_id:
            return {"scene": scene}
    raise HTTPException(status_code=404, detail=f"Scene {scene_id} not found")


@app.post("/api/clip/regenerate")
def regenerate_clip(payload: RegenerateClipRequest):
    raw, scenes = _load_prompt_raw()

    target_idx = -1
    for i, scene in enumerate(scenes):
        if int(scene.get("scene_id", -1)) == payload.scene_id:
            target_idx = i
            break

    if target_idx == -1:
        raise HTTPException(status_code=404, detail=f"Scene {payload.scene_id} not found")

    if payload.scene_json is not None:
        replacement = dict(payload.scene_json)
        replacement["scene_id"] = payload.scene_id
        scenes[target_idx] = replacement
        if isinstance(raw, dict):
            raw["scenes"] = scenes
        else:
            raw = scenes
        _save_prompt_raw(raw)

    override_path = DATA_DIR / f"scene_override_{payload.scene_id}.json"
    override_path.write_text(json.dumps(scenes[target_idx], ensure_ascii=True, indent=2), encoding="utf-8")

    cmd = [
        sys.executable,
        "regenerate_clip.py",
        "--scene-id",
        str(payload.scene_id),
        "--override-file",
        str(override_path),
    ]
    # cmd.append("--headless")
    if payload.profile:
        cmd += ["--profile", payload.profile]

    pid = _start_background_process(cmd)
    return {
        "ok": True,
        "pid": pid,
        "command": cmd,
        "message": f"Clip regeneration started for scene {payload.scene_id}. All clips will be re-merged into the final video when done.",
    }


@app.post("/api/run/stop")
def stop_run():
    with lock:
        if not runner.running():
            return {"ok": True, "message": "No running pipeline"}

        proc = runner.process
        assert proc is not None
        proc.terminate()

    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)

    # Kill any leftover Chrome processes spawned by the pipeline
    import os, signal
    try:
        result = subprocess.run(
            ["pkill", "-f", "chrome.*remote-debugging-port"],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass

    return {"ok": True, "return_code": proc.returncode}


@app.get("/api/run/status")
def run_status():
    with lock:
        is_running = runner.running()
        pid = runner.process.pid if runner.process else None
        return_code = runner.process.poll() if runner.process else None
        command = runner.command
        started_at = runner.started_at

    state = _read_json(STATE_FILE, {})
    completed = len(state.get("completed_clips", [])) if state else 0
    total = state.get("total_clips", 0) if state else 0
    progress = (completed / total * 100.0) if total else 0.0

    return {
        "running": is_running,
        "pid": pid,
        "return_code": return_code,
        "command": command,
        "started_at": started_at,
        "uptime_seconds": (time.time() - started_at) if started_at else 0,
        "pipeline_state": state,
        "progress": {
            "completed": completed,
            "total": total,
            "percent": round(progress, 2),
        },
    }


@app.get("/api/logs")
def get_logs(source: str = Query("pipeline", pattern="^(pipeline|runner)$"), lines: int = 200):
    lines = max(10, min(lines, 2000))
    if source == "pipeline":
        content = "".join(_tail_lines(PIPELINE_LOG, lines))
        return {"source": source, "content": content}

    with lock:
        content = "\n".join(list(runner.log_buffer)[-lines:])
    return {"source": source, "content": content}


@app.get("/api/files")
def list_files():
    outputs = _list_video_files(OUTPUT_DIR, limit=20, include_grok_urls=False)
    clips = _list_video_files(CLIPS_DIR, limit=50, include_grok_urls=True)
    return {"output": outputs, "clips": clips}


@app.get("/api/file")
def serve_file(path: str):
    target = (ROOT / path).resolve()
    try:
        target.relative_to(ROOT)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")

    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(target)


ALLOWED_IMG_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@app.post("/api/upload/reference-image")
async def upload_reference_image(file: UploadFile = File(...)):
    """Upload a reference image for the first scene."""
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_IMG_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Invalid file type. Allowed: {', '.join(ALLOWED_IMG_EXTENSIONS)}")

    # Clear old reference images
    for old in REF_IMG_DIR.iterdir():
        if old.is_file():
            old.unlink()

    safe_name = f"reference{ext}"
    dest = REF_IMG_DIR / safe_name
    content = await file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10MB)")
    dest.write_bytes(content)
    return {"ok": True, "path": str(dest.relative_to(ROOT)), "size": len(content)}


@app.get("/api/reference-image")
def get_reference_image():
    """Get current reference image info."""
    for ext in ALLOWED_IMG_EXTENSIONS:
        img = REF_IMG_DIR / f"reference{ext}"
        if img.exists():
            rel = img.relative_to(ROOT)
            return {"exists": True, "path": str(rel), "url": f"/api/file?path={rel.as_posix()}", "size": img.stat().st_size}
    return {"exists": False}


@app.delete("/api/reference-image")
def delete_reference_image():
    """Remove the reference image."""
    for old in REF_IMG_DIR.iterdir():
        if old.is_file():
            old.unlink()
    return {"ok": True}


@app.get("/api/system")
def system_info():
    return {
        "python": sys.version,
        "cwd": str(ROOT),
        "prompt_path": str(PROMPT_FILE),
        "pipeline_log": str(PIPELINE_LOG),
    }
