#!/usr/bin/env python3
"""
main.py — Cinematic video generation pipeline.

Supports two video generator backends (selectable via config.json "video_generator"):
  - "grok"  : Scrape Grok /imagine page (manual login, cookie persistence)
  - "arena" : Arena AI via Botasaurus (auto account creation & rotation)

Usage:
    python main.py                # Normal run (resume-aware)
    python main.py --fresh        # Start fresh (ignore resume state)
    python main.py --auth-grok    # Log in to Grok and save cookies, then exit
"""

import sys
import json
import time
import shutil
import logging
import argparse
from pathlib import Path

from pipeline.config import (
    PROJECT_ROOT, get_config, CLIPS_DIR, FRAMES_DIR, OUTPUT_DIR,
    CLIP_DURATION,
)
from pipeline.pipeline_logger import (
    setup_logging, SceneLogger, ClipLogger, ProgressTracker,
)
from pipeline.prompt_loader import load_prompt
from pipeline.scene_scheduler import build_schedule
from pipeline.grok_prompt_builder import build_prompt
from pipeline.botasaurus_video_generator import BotasaurusVideoGenerator, GenerationResult
from pipeline.grok_video_generator import GrokVideoGenerator
from pipeline.frame_extractor import extract_key_frames, check_ffmpeg
from pipeline.clip_manager import ClipManager, ClipRecord
from pipeline.video_merger import merge_clips
from pipeline.resume_manager import ResumeManager
from pipeline.tts_narrator import generate_narration, overlay_narration_on_clip
from pipeline.arena_account_manager import ArenaAccountManager, ArenaRateLimitError


def parse_args():
    parser = argparse.ArgumentParser(description="Cinematic video pipeline")
    parser.add_argument("--fresh", action="store_true", help="Ignore resume state, start fresh")
    parser.add_argument("--prompt", default="prompt.json", help="Path to prompt file")
    parser.add_argument("--auth-grok", action="store_true",
                        help="Log in to Grok manually and save cookies, then exit")
    # Legacy flags kept for API compatibility (ignored)
    parser.add_argument("--headless", action="store_true", help="(ignored)")
    parser.add_argument("--headed", action="store_true", help="(ignored)")
    parser.add_argument("--profile", default=None, help="(ignored)")
    parser.add_argument("--generator", default=None, help="(ignored)")
    return parser.parse_args()


def main():
    args = parse_args()
    config = get_config()

    # ── Logging ──────────────────────────────────────────────────────
    setup_logging(log_file=PROJECT_ROOT / "pipeline.log", level="INFO")
    logger = logging.getLogger("pipeline.main")

    # ── Auth-only mode (Grok) ─────────────────────────────────────
    if args.auth_grok:
        gen = GrokVideoGenerator(
            cookie_ttl=config.get("grok_cookie_ttl", 604800),
        )
        if gen.authenticate():
            logger.info("Grok authentication successful — cookies saved")
        else:
            logger.error("Grok authentication failed")
            sys.exit(1)
        return

    # ── Preflight ────────────────────────────────────────────────────
    if not check_ffmpeg():
        logger.error("ffmpeg/ffprobe not found — install them first")
        sys.exit(1)

    # ── Load prompt ──────────────────────────────────────────────────
    prompt_path = PROJECT_ROOT / args.prompt
    prompt = load_prompt(prompt_path)
    if not prompt.scenes:
        logger.error("No scenes in prompt file: %s", prompt_path)
        sys.exit(1)

    logger.info("Loaded %d scenes from %s", len(prompt.scenes), prompt_path.name)

    # ── Schedule ─────────────────────────────────────────────────────
    clip_duration = config.get("clip_duration", CLIP_DURATION)
    schedule = build_schedule(prompt, clip_duration=clip_duration)
    logger.info("Schedule: %d clips, ~%ds total", schedule.total_clips, schedule.total_duration)

    # ── Managers ─────────────────────────────────────────────────────
    clip_mgr = ClipManager(CLIPS_DIR)
    resume_mgr = ResumeManager(PROJECT_ROOT / "data")

    completed_clips: set = set()
    if args.fresh:
        logger.info("Fresh start — clearing all clips and state")
        if CLIPS_DIR.exists():
            for child in CLIPS_DIR.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
                elif child.name != "clips_meta.json":
                    child.unlink()
        state_file = PROJECT_ROOT / "data" / "pipeline_state.json"
        if state_file.exists():
            state_file.unlink()
    else:
        existing = resume_mgr.load_existing()
        if existing and existing.status in ("running", "paused"):
            completed_clips = set(existing.completed_clips)
            logger.info(
                "Resuming run %s — %d/%d clips done",
                existing.run_id, len(completed_clips), schedule.total_clips,
            )
        else:
            completed_clips = clip_mgr.get_completed_clip_ids()
            if completed_clips:
                logger.info("Found %d previously completed clips", len(completed_clips))

    state = resume_mgr.start_new_run(schedule.total_clips)
    if completed_clips:
        state.completed_clips = list(completed_clips)

    progress = ProgressTracker(schedule.total_clips, logging.getLogger("pipeline.progress"))

    # ── Generator setup ──────────────────────────────────────────
    video_backend = config.get("video_generator", "grok")
    logger.info("Video generator backend: %s", video_backend)

    acct_mgr = None
    active_account = None
    account_limit = 0
    proxy_url = ""

    if video_backend == "arena":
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
            trim_seconds=config.get("arena_trim_seconds", 8),
        )
        logger.info("Arena mode: %d accounts saved, limit %d", acct_mgr.account_count(), account_limit)
    else:
        generator = GrokVideoGenerator(
            timeout=config.get("generation_timeout", 300),
            max_retries=config.get("max_retries", 3),
            download_dir=str(CLIPS_DIR),
            trim_seconds=config.get("grok_trim_seconds", 0),
            cookie_ttl=config.get("grok_cookie_ttl", 604800),
        )
        if not generator.ensure_authenticated():
            logger.error("Grok authentication failed — cannot continue")
            sys.exit(1)
        logger.info("Grok mode: cookies valid, ready to generate")

    # ── Generate ─────────────────────────────────────────────────────
    try:
        generator.start_browser()

        previous_summary = ""
        last_frame_paths: list[str] = []

        # Check for user-uploaded reference image for first scene
        ref_img_dir = PROJECT_ROOT / "data" / "reference_images"
        if ref_img_dir.exists():
            for img in ref_img_dir.iterdir():
                if img.is_file() and img.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    last_frame_paths = [str(img)]
                    logger.info("Using uploaded reference image for first scene: %s", img.name)
                    break

        for scene_plan in schedule.scene_plans:
            scene = scene_plan.scene
            scene_log = SceneLogger(logging.getLogger("pipeline.scene"), scene.scene_id)
            scene_log.info(
                "Starting scene %d: '%s' (%d clip)",
                scene.scene_id, scene.description[:60], scene_plan.clip_count,
            )

            for clip_plan in scene_plan.clips:
                clip_id = clip_plan.clip_id
                clip_log = ClipLogger(logging.getLogger("pipeline.clip"), scene.scene_id, clip_id)

                # ── Skip if already done (resume) ───────────
                if clip_id in completed_clips:
                    clip_log.info("Skipping (already done): %s", clip_id)
                    existing_clip = clip_mgr.get_clip(clip_id)
                    if existing_clip and existing_clip.frame_path:
                        existing_paths = [
                            p.strip() for p in existing_clip.frame_path.split(",")
                            if p.strip() and Path(p.strip()).exists()
                        ]
                        last_frame_paths = existing_paths[-1:] if existing_paths else []
                        previous_summary = existing_clip.summary
                    continue

                # ── Decide whether to use reference frames ──
                is_continuation = clip_plan.clip_index > 0
                use_ref = (scene.continuous_with_previous or is_continuation) and bool(last_frame_paths)

                has_reference_frame = use_ref
                ref_frames: list[str] = []
                if use_ref:
                    valid_ref = [p for p in last_frame_paths if Path(p).exists()]
                    ref_frames = valid_ref[-1:] if valid_ref else []
                    if ref_frames:
                        reason = "within-scene" if is_continuation else "continuous_with_previous"
                        clip_log.info("Continuity ON (%s) — %d ref frames", reason, len(ref_frames))
                    else:
                        has_reference_frame = False
                else:
                    clip_log.info("Continuity OFF — fresh scene")

                # ── Build prompt ─────────────────────────────
                clip_log.info("Generating %s (%.1fs, %s)", clip_id, clip_plan.duration,
                              "continuation" if has_reference_frame else "fresh")

                grok_prompt = build_prompt(
                    prompt=prompt, scene=scene, clip=clip_plan,
                    previous_clip_summary=previous_summary,
                    has_reference_frame=has_reference_frame,
                    include_narration=config.get("grok_narration", False),
                )

                # ── Register clip ────────────────────────────
                clip_path = clip_mgr.get_clip_path(scene.scene_id, clip_id)
                frame_dir = clip_mgr.get_frame_dir(scene.scene_id)

                record = ClipRecord(
                    clip_id=clip_id, scene_id=scene.scene_id,
                    clip_index=clip_plan.clip_index, duration=clip_plan.duration,
                    video_path=str(clip_path), prompt_used=grok_prompt[:1000],
                    status="generating", timestamp=time.strftime("%Y-%m-%dT%H:%M:%S"),
                )
                clip_mgr.register_clip(record)
                resume_mgr.mark_clip_started(scene.scene_id, clip_id)

                # ── Generate clip ─────────────────────────
                result = None

                if video_backend == "arena" and acct_mgr:
                    # Arena mode: account rotation with cooldown
                    max_account_retries = 3
                    for _acct_attempt in range(max_account_retries):
                        need_new = (
                            active_account is None
                            or not active_account.is_available(acct_mgr._cooldown)
                        )
                        if need_new:
                            try:
                                new_acct = acct_mgr.get_next_account_for_video(
                                    account_limit, proxy_url=proxy_url or "",
                                )
                            except ArenaRateLimitError:
                                clip_log.warning("All accounts rate-limited")
                                new_acct = None
                            except Exception as acct_err:
                                clip_log.error("Account retrieval failed: %s", acct_err)
                                new_acct = None

                            if new_acct:
                                if new_acct.email and new_acct.password:
                                    generator.login_with_credentials(new_acct.email, new_acct.password)
                                    clip_log.info("Using account %s (%d/%d)",
                                                  new_acct.name, acct_mgr.account_count(), account_limit)
                                    active_account = new_acct
                                else:
                                    clip_log.warning("Account %s has no credentials — creating new", new_acct.name)
                                    try:
                                        new_acct = acct_mgr.create_account_headless(proxy_url or "")
                                        if new_acct and new_acct.email and new_acct.password:
                                            generator.login_with_credentials(new_acct.email, new_acct.password)
                                            active_account = new_acct
                                            clip_log.info("Created & using %s", new_acct.name)
                                        else:
                                            clip_log.error("Account creation returned no credentials")
                                            new_acct = None
                                    except Exception as e:
                                        clip_log.error("Account creation failed: %s", e)
                                        new_acct = None

                            if not new_acct:
                                clip_log.error("No account available for %s", clip_id)
                                result = GenerationResult(success=False, error="Account creation failed")
                                break

                        # Generate via Arena
                        result = generator.generate_clip(
                            prompt_text=grok_prompt, output_path=clip_path,
                            reference_frames=ref_frames if ref_frames else None,
                            clip_duration=clip_plan.duration,
                        )

                        if result.success and active_account:
                            acct_mgr.mark_video_generated(active_account.name)
                            break
                        elif result.rate_limited and active_account:
                            acct_mgr.mark_rate_limited(active_account.name)
                            clip_log.warning("Rate-limited on %s — will rotate", clip_id)
                            active_account = None
                        elif not result.success and active_account:
                            error_lower = (result.error or "").lower()
                            if "account_not_recognized" in error_lower:
                                clip_log.warning(
                                    "Account %s not recognized — invalidating & retrying",
                                    active_account.name,
                                )
                                acct_mgr.mark_rate_limited(active_account.name)
                                active_account = None
                                continue
                            elif any(kw in error_lower for kw in ["login", "auth", "unauthorized", "password"]):
                                clip_log.warning("Account %s auth error — forcing rotation", active_account.name)
                                active_account = None
                            break
                        else:
                            break
                else:
                    # Grok mode: direct generation with saved cookies
                    result = generator.generate_clip(
                        prompt_text=grok_prompt, output_path=clip_path,
                        reference_frames=ref_frames if ref_frames else None,
                        clip_duration=clip_plan.duration,
                    )

                # ── Post-generation ──────────────────────────
                if result.success:
                    extracted_frames = extract_key_frames(clip_path, output_dir=frame_dir)
                    only_last = [str(f) for f in extracted_frames if Path(f).exists()]
                    last_frame_paths = only_last[-1:] if only_last else []
                    previous_summary = result.summary or f"Clip {clip_plan.clip_index + 1} of scene {scene.scene_id}"

                    record.status = "done"
                    record.video_path = result.video_path or str(clip_path)
                    record.grok_url = result.grok_url or ""
                    record.frame_path = ",".join(last_frame_paths)
                    record.summary = previous_summary

                    # TTS narration
                    enable_tts = config.get("tts_enabled", True)
                    if enable_tts and scene.narration and not config.get("grok_narration", False):
                        try:
                            narration_text = scene.narration.strip()
                            if narration_text:
                                narration_audio = CLIPS_DIR / f"{clip_id}_narration.mp3"
                                clip_log.info("Generating TTS: %s...", narration_text[:60])
                                audio_path = generate_narration(
                                    text=narration_text, output_path=str(narration_audio),
                                    lang=config.get("tts_language"), voice_override=config.get("tts_voice"),
                                )
                                if audio_path and Path(audio_path).exists():
                                    narrated_path = CLIPS_DIR / f"{clip_id}_narrated.mp4"
                                    overlaid = overlay_narration_on_clip(
                                        video_path=str(result.video_path or clip_path),
                                        narration_path=str(audio_path), output_path=str(narrated_path),
                                    )
                                    if overlaid:
                                        narrated_path.replace(result.video_path or clip_path)
                                        clip_log.info("Narration overlaid on clip")
                        except Exception as e:
                            clip_log.warning("TTS narration error: %s", e)

                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_completed(clip_id)
                    progress.clip_done(clip_id)
                    clip_log.info("Clip generated in %.0fs: %s", result.generation_time, clip_path.name)
                else:
                    record.status = "failed"
                    record.error = result.error
                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_failed(clip_id, result.error)
                    progress.clip_failed(clip_id, result.error)
                    clip_log.error("Failed to generate %s: %s", clip_id, result.error)

            scene_log.info("Scene %d complete", scene.scene_id)

    except KeyboardInterrupt:
        logger.warning("Pipeline interrupted by user")
        resume_mgr.mark_paused("Interrupted by user")
        generator.stop_browser()
        sys.exit(0)
    except Exception as e:
        logger.exception("Pipeline error: %s", e)
        resume_mgr.mark_paused(str(e))
        generator.stop_browser()
        sys.exit(1)

    generator.stop_browser()

    # ── Merge ────────────────────────────────────────────────────────
    logger.info("All clips generated — merging...")
    clip_paths = clip_mgr.get_all_completed_paths()
    if clip_paths:
        output_path = PROJECT_ROOT / config.get("output_path", "output/final_video.mp4")
        merged = merge_clips(
            clip_paths=clip_paths, output_path=output_path,
            resolution=config.get("resolution", "1920x1080"), fps=config.get("fps", 30),
        )
        if merged:
            logger.info("Final video: %s", merged)
        else:
            logger.error("Merge failed")
    else:
        logger.warning("No clips to merge")

    resume_mgr.mark_completed()
    logger.info(progress.summary())


if __name__ == "__main__":
    main()
