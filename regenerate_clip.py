#!/usr/bin/env python3
"""
regenerate_clip.py — Regenerate one clip from a single scene override.

Used by the web API for targeted clip regeneration via Botasaurus.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from pipeline.clip_manager import ClipManager, ClipRecord
from pipeline.config import CLIPS_DIR, PROJECT_ROOT, get_config
from pipeline.frame_extractor import check_ffmpeg, extract_key_frames
from pipeline.grok_prompt_builder import build_prompt
from pipeline.prompt_loader import load_prompt
from pipeline.scene_scheduler import build_schedule
from pipeline.botasaurus_video_generator import BotasaurusVideoGenerator
from pipeline.arena_account_manager import ArenaAccountManager, ArenaRateLimitError
from pipeline.video_merger import merge_clips


def parse_args():
    p = argparse.ArgumentParser(description="Regenerate a single clip")
    p.add_argument("--scene-id", type=int, required=True, help="Scene ID from prompt.json")
    p.add_argument("--override-file", required=True, help="Path to single-scene JSON override")
    # Legacy flags (ignored)
    p.add_argument("--headless", action="store_true", help="(ignored)")
    p.add_argument("--profile", default=None, help="(ignored)")
    return p.parse_args()


def _load_prompt_raw(path: Path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw, raw, 7
    if isinstance(raw, dict):
        scenes = raw.get("scenes", [])
        scene_dur = int(raw.get("scene_duration_seconds", 7) or 7)
        return raw, scenes, scene_dur
    raise ValueError("Invalid prompt.json format")


def main():
    args = parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    log = logging.getLogger("pipeline.regenerate")

    if not check_ffmpeg():
        log.error("ffmpeg/ffprobe not found")
        sys.exit(1)

    prompt_path = PROJECT_ROOT / "prompt.json"
    override_path = Path(args.override_file)

    if not prompt_path.exists():
        log.error("prompt.json not found")
        sys.exit(1)
    if not override_path.exists():
        log.error("Override file not found: %s", override_path)
        sys.exit(1)

    try:
        raw, scenes, default_scene_duration = _load_prompt_raw(prompt_path)
    except Exception as e:
        log.error("Failed loading prompt.json: %s", e)
        sys.exit(1)

    override_scene = json.loads(override_path.read_text(encoding="utf-8"))
    override_scene["scene_id"] = args.scene_id

    single_prompt = {
        "scene_duration_seconds": default_scene_duration,
        "scenes": [override_scene],
    }
    temp_prompt = PROJECT_ROOT / "data" / f"single_scene_prompt_{args.scene_id}.json"
    temp_prompt.parent.mkdir(parents=True, exist_ok=True)
    temp_prompt.write_text(json.dumps(single_prompt, ensure_ascii=True, indent=2), encoding="utf-8")

    prompt = load_prompt(temp_prompt)
    if not prompt.scenes:
        log.error("No scene in generated single-scene prompt")
        sys.exit(1)

    config = get_config()
    schedule = build_schedule(prompt, clip_duration=config.get("clip_duration", 7))
    scene_plan = schedule.scene_plans[0]
    scene = scene_plan.scene
    clip_plan = scene_plan.clips[0]
    clip_id = clip_plan.clip_id

    clip_mgr = ClipManager(CLIPS_DIR)
    clip_path = clip_mgr.get_clip_path(args.scene_id, clip_id)
    frame_dir = clip_mgr.get_frame_dir(args.scene_id)

    # Reuse previous scene's last frame for continuity
    previous_summary = ""
    ref_frames: list[str] = []
    if bool(scene.continuous_with_previous) and args.scene_id > 1:
        prev_clip_id = f"scene{args.scene_id - 1}_clip000"
        prev_record = clip_mgr.get_clip(prev_clip_id)
        if prev_record and prev_record.frame_path:
            prev_paths = [
                p.strip() for p in prev_record.frame_path.split(",")
                if p.strip() and Path(p.strip()).exists()
            ]
            ref_frames = prev_paths[-1:] if prev_paths else []
            previous_summary = prev_record.summary or ""

    has_reference_frame = bool(ref_frames)
    final_prompt = build_prompt(
        prompt=prompt, scene=scene, clip=clip_plan,
        previous_clip_summary=previous_summary,
        has_reference_frame=has_reference_frame,
        include_narration=config.get("grok_narration", False),
    )

    # Account management
    acct_mgr = ArenaAccountManager(
        credentials_dir=PROJECT_ROOT / "credentials",
        cooldown=config.get("arena_account_cooldown", 86400),
    )
    account_limit = config.get("arena_profile_limits", 500)
    proxy_url = config.get("arena_proxy", "")

    generator = BotasaurusVideoGenerator(
        timeout=config.get("generation_timeout", 300),
        max_retries=config.get("max_retries", 3),
        download_dir=str(CLIPS_DIR),
    )

    # Get an available account
    try:
        acct = acct_mgr.get_next_account_for_video(account_limit, proxy_url=proxy_url or "")
    except (ArenaRateLimitError, Exception) as e:
        log.error("No account available: %s", e)
        sys.exit(1)

    if not acct or not acct.email or not acct.password:
        log.error("No account with credentials available")
        sys.exit(1)

    generator.login_with_credentials(acct.email, acct.password)
    log.info("Regenerating clip %s from scene %d using account %s", clip_id, args.scene_id, acct.name)

    result = None
    started = time.time()
    try:
        generator.start_browser()
        result = generator.generate_clip(
            prompt_text=final_prompt, output_path=clip_path,
            reference_frames=ref_frames if ref_frames else None,
            clip_duration=clip_plan.duration,
        )
    finally:
        generator.stop_browser()

    if result and result.success:
        acct_mgr.mark_video_generated(acct.name)
    elif result and result.rate_limited:
        acct_mgr.mark_rate_limited(acct.name)

    if not result or not result.success:
        err = result.error if result else "Unknown generation error"
        log.error("Clip regeneration failed: %s", err)
        clip_mgr.register_clip(
            ClipRecord(
                clip_id=clip_id, scene_id=args.scene_id,
                clip_index=clip_plan.clip_index, duration=clip_plan.duration,
                video_path=str(clip_path), frame_path="",
                prompt_used=final_prompt[:1000], summary="",
                status="failed", error=err,
                timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
        )
        sys.exit(1)

    extracted = extract_key_frames(clip_path, output_dir=frame_dir)
    valid_frames = [str(p) for p in extracted if Path(p).exists()]
    last_frame_paths = valid_frames[-1:] if valid_frames else []

    clip_mgr.register_clip(
        ClipRecord(
            clip_id=clip_id, scene_id=args.scene_id,
            clip_index=clip_plan.clip_index, duration=clip_plan.duration,
            video_path=result.video_path or str(clip_path),
            frame_path=",".join(last_frame_paths),
            prompt_used=final_prompt[:1000],
            summary=result.summary or f"Regenerated scene {args.scene_id}",
            status="done", error="",
            timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
        )
    )

    elapsed = time.time() - started
    log.info("Clip regenerated successfully: %s in %.1fs", clip_path.name, elapsed)

    # Re-merge all completed clips
    if config.get("merge_clips", True):
        log.info("Re-merging all completed clips...")
        all_paths = clip_mgr.get_all_completed_paths()
        if all_paths:
            output_path = PROJECT_ROOT / config.get("output_path", "output/final_video.mp4")
            merged = merge_clips(
                clip_paths=all_paths, output_path=output_path,
                resolution=config.get("resolution", "1920x1080"), fps=config.get("fps", 30),
            )
            if merged:
                log.info("All clips re-merged -> %s", merged)


if __name__ == "__main__":
    main()
