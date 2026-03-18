#!/usr/bin/env python3
"""
main.py — Cinematic video generation pipeline.

Reads prompt.json, generates video clips via Grok's /imagine page,
extracts key frames for visual continuity, and merges everything
into a final video.

Usage:
    python main.py               # Normal run (resume-aware)
    python main.py --auth        # Authenticate with Grok first
    python main.py --fresh       # Start fresh (ignore resume state)
"""

import sys
import time
import logging
import argparse
from pathlib import Path

# ── Pipeline imports ─────────────────────────────────────────────────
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
from pipeline.camufox_video_generator import CamufoxVideoGenerator
from pipeline.frame_extractor import extract_last_frame, check_ffmpeg
from pipeline.clip_manager import ClipManager, ClipRecord
from pipeline.video_merger import merge_clips
from pipeline.resume_manager import ResumeManager


def parse_args():
    parser = argparse.ArgumentParser(description="Cinematic video pipeline")
    parser.add_argument("--auth", action="store_true", help="Authenticate with Grok")
    parser.add_argument("--fresh", action="store_true", help="Ignore resume state, start fresh")
    parser.add_argument("--prompt", default="prompt.json", help="Path to prompt file")
    parser.add_argument("--headless", action="store_true", help="Run browser headless")
    parser.add_argument("--profile", default=None, help="CamoufFox profile name")
    # Account management
    parser.add_argument("--add-account", metavar="NAME", help="Save current Chrome cookies as a named Grok account")
    parser.add_argument("--list-accounts", action="store_true", help="List all saved Grok accounts")
    parser.add_argument("--create-account", metavar="NAME", nargs="?", const="",
                        help="Auto-create a Grok account via temp-mail (NAME optional)")
    parser.add_argument("--create-accounts", type=int, metavar="N",
                        help="Auto-create N Grok accounts via temp-mail")
    return parser.parse_args()


def main():
    args = parse_args()
    config = get_config()

    # ── Logging ──────────────────────────────────────────────────────
    logger = setup_logging(
        log_file=PROJECT_ROOT / "pipeline.log",
        level="INFO",
    )
    logger = logging.getLogger("pipeline.main")

    # ── Auth mode ────────────────────────────────────────────────────
    if args.auth:
        gen = CamufoxVideoGenerator(
            profile_name=args.profile or config.get("camoufox_profile", "grok_default"),
            headless=False,
            grok_url=config.get("grok_url", "https://grok.com"),
        )
        gen.authenticate()
        return

    # ── Account management modes ──────────────────────────────────────
    from pipeline.account_manager import AccountManager
    acct_mgr = AccountManager(PROJECT_ROOT / "credentials")

    if args.list_accounts:
        acct_mgr.print_accounts()
        return

    if args.add_account:
        acct_mgr.add_account_interactive(args.add_account, PROJECT_ROOT)
        return

    if args.create_account is not None or args.create_accounts:
        from pipeline.grok_account_creator import GrokAccountCreator
        creator = GrokAccountCreator(
            account_manager=acct_mgr,
            project_root=PROJECT_ROOT,
            headless=args.headless,
        )
        count = args.create_accounts or 1
        names: list = []
        if args.create_account:
            names = [args.create_account]
        for i in range(count):
            name = names[i] if i < len(names) else None
            success = creator.create_account(account_name=name)
            if not success:
                logger.error("Failed to create account %d/%d", i + 1, count)
            if i < count - 1:
                time.sleep(5)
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

    logger.info(
        "Loaded %d scenes from %s", len(prompt.scenes), prompt_path.name
    )

    # ── Schedule ─────────────────────────────────────────────────────
    clip_duration = config.get("clip_duration", CLIP_DURATION)
    schedule = build_schedule(prompt, clip_duration=clip_duration)
    logger.info(
        "Schedule: %d clips, ~%ds total",
        schedule.total_clips, schedule.total_duration,
    )

    # ── Managers ─────────────────────────────────────────────────────
    clip_mgr = ClipManager(CLIPS_DIR)
    resume_mgr = ResumeManager(PROJECT_ROOT / "data")

    # Resume or fresh start
    completed_clips: set = set()
    if not args.fresh:
        existing = resume_mgr.load_existing()
        if existing and existing.status in ("running", "paused"):
            completed_clips = set(existing.completed_clips)
            logger.info(
                "Resuming run %s — %d/%d clips done",
                existing.run_id,
                len(completed_clips),
                schedule.total_clips,
            )
        else:
            completed_clips = clip_mgr.get_completed_clip_ids()
            if completed_clips:
                logger.info("Found %d previously completed clips", len(completed_clips))

    state = resume_mgr.start_new_run(schedule.total_clips)
    if completed_clips:
        state.completed_clips = list(completed_clips)

    progress = ProgressTracker(schedule.total_clips, logging.getLogger("pipeline.progress"))

    # ── Generator ────────────────────────────────────────────────────
    generator = CamufoxVideoGenerator(
        profile_name=args.profile or config.get("camoufox_profile", "grok_default"),
        headless=args.headless or config.get("camoufox_headless", False),
        grok_url=config.get("grok_url", "https://grok.com"),
        timeout=config.get("generation_timeout", 300),
        max_retries=config.get("max_retries", 3),
        download_dir=str(CLIPS_DIR),
    )

    # ── Generate ─────────────────────────────────────────────────────
    try:
        generator.start_browser()

        previous_summary = ""
        last_frame_paths: list[str] = []

        for scene_plan in schedule.scene_plans:
            scene = scene_plan.scene
            scene_log = SceneLogger(logging.getLogger("pipeline.scene"), scene.scene_id)
            scene_log.info(
                "Starting scene %d: '%s' (%d clip)",
                scene.scene_id,
                scene.description[:60],
                scene_plan.clip_count,
            )

            for clip_plan in scene_plan.clips:
                clip_id = clip_plan.clip_id
                clip_log = ClipLogger(
                    logging.getLogger("pipeline.clip"),
                    scene.scene_id, clip_id,
                )

                # ── Skip if already done (resume) ───────────
                if clip_id in completed_clips:
                    clip_log.info("Skipping (already done): %s", clip_id)
                    existing_clip = clip_mgr.get_clip(clip_id)
                    if existing_clip and existing_clip.frame_path:
                        all_paths = [
                            p.strip() for p in existing_clip.frame_path.split(",")
                            if p.strip() and Path(p.strip()).exists()
                        ]
                        if not all_paths:
                            clip_log.warning(
                                "All previously extracted frames for %s are missing on disk",
                                clip_id,
                            )
                        # Use only the last frame for reference (1 image, not 3)
                        last_frame_paths = [all_paths[-1]] if all_paths else []
                        previous_summary = existing_clip.summary
                    continue

                # ── Decide whether to use reference frames ──
                # continuous_with_previous: feed frames from previous scene
                # Within the same scene (clip_index > 0): always feed frames
                is_continuation_within_scene = clip_plan.clip_index > 0
                use_ref = (scene.continuous_with_previous or is_continuation_within_scene) and bool(last_frame_paths)

                has_reference_frame = use_ref
                ref_frames: list[str] = []
                if use_ref:
                    ref_frames = [p for p in last_frame_paths if Path(p).exists()]
                    if ref_frames:
                        reason = "within-scene continuation" if is_continuation_within_scene else "continuous_with_previous"
                        clip_log.info(
                            "Continuity ON (%s) — using %d reference frames: %s",
                            reason,
                            len(ref_frames),
                            [Path(p).name for p in ref_frames],
                        )
                    else:
                        has_reference_frame = False
                else:
                    if not scene.continuous_with_previous:
                        clip_log.info("Continuity OFF — fresh scene (no reference frames)")
                    else:
                        clip_log.info("No previous frames available yet")

                # ── Build prompt ─────────────────────────────
                clip_log.info(
                    "Generating %s (%.1fs, %s)",
                    clip_id,
                    clip_plan.duration,
                    "continuation" if has_reference_frame else "fresh",
                )

                grok_prompt = build_prompt(
                    prompt=prompt,
                    scene=scene,
                    clip=clip_plan,
                    previous_clip_summary=previous_summary,
                    has_reference_frame=has_reference_frame,
                )

                # ── Register clip ────────────────────────────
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
                resume_mgr.mark_clip_started(scene.scene_id, clip_id)

                # ── Generate clip ────────────────────────────
                result = generator.generate_clip(
                    prompt_text=grok_prompt,
                    output_path=clip_path,
                    reference_frames=ref_frames if ref_frames else None,
                    clip_duration=clip_plan.duration,
                )

                if result.success:
                    # Extract only the last frame for visual continuity (1 image, not 3)
                    last_frame = extract_last_frame(clip_path)
                    last_frame_paths = [str(last_frame)] if last_frame else []
                    previous_summary = result.summary or f"Clip {clip_plan.clip_index + 1} of scene {scene.scene_id}"

                    record.status = "done"
                    record.video_path = result.video_path or str(clip_path)
                    record.frame_path = ",".join(last_frame_paths)
                    record.summary = previous_summary
                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_completed(clip_id)
                    progress.clip_done(clip_id)

                    clip_log.info(
                        "✅ Clip generated in %.0fs: %s",
                        result.generation_time, clip_path.name,
                    )
                else:
                    record.status = "failed"
                    record.error = result.error
                    clip_mgr.register_clip(record)
                    resume_mgr.mark_clip_failed(clip_id, result.error)
                    progress.clip_failed(clip_id, result.error)

                    clip_log.error(
                        "Failed to generate %s: %s",
                        clip_id, result.error,
                    )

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
            clip_paths=clip_paths,
            output_path=output_path,
            resolution=config.get("resolution", "1920x1080"),
            fps=config.get("fps", 30),
        )
        if merged:
            logger.info("🎬 Final video: %s", merged)
        else:
            logger.error("Merge failed")
    else:
        logger.warning("No clips to merge")

    resume_mgr.mark_completed()
    logger.info(progress.summary())


if __name__ == "__main__":
    main()
