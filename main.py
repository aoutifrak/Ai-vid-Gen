#!/usr/bin/env python3
"""
main.py — Cinematic video generation pipeline.

Reads prompt.json, generates video clips via Arena.ai's /video page,
extracts key frames for visual continuity, and merges everything
into a final video.

Usage:
    python main.py               # Normal run (resume-aware)
    python main.py --auth        # Authenticate with Arena.ai first
    python main.py --fresh       # Start fresh (ignore resume state)
"""

import sys
import time
import logging
import argparse
from pathlib import Path

# -- Pipeline imports --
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
from pipeline.chrome_video_generator import ChromeVideoGenerator
from pipeline.arena_video_generator import ArenaVideoGenerator
from pipeline.video_generator_factory import create_video_generator
from pipeline.frame_extractor import extract_key_frames, check_ffmpeg
from pipeline.clip_manager import ClipManager, ClipRecord
from pipeline.video_merger import merge_clips
from pipeline.resume_manager import ResumeManager
from pipeline.account_manager import AccountManager
from pipeline.arena_account_manager import ArenaAccountManager
from pipeline.grok_account_bootstrap import GrokAccountBootstrapper
from pipeline.arena_account_bootstrap import ArenaAccountBootstrapper


def parse_args():
    parser = argparse.ArgumentParser(description="Cinematic video pipeline")
    parser.add_argument("--auth", action="store_true", help="Authenticate with video backend")
    parser.add_argument(
        "--auto-create-accounts",
        type=int,
        default=0,
        help="Automatically create N accounts using temp mail and save reusable cookies",
    )
    parser.add_argument("--fresh", action="store_true", help="Ignore resume state, start fresh")
    parser.add_argument("--prompt", default="prompt.json", help="Path to prompt file")
    parser.add_argument("--headless", action="store_true", help="Run browser headless")
    parser.add_argument("--profile", default=None, help="Chrome profile name")
    parser.add_argument(
        "--backend",
        choices=["arena", "chrome", "g4f", "veo3"],
        default=None,
        help="Video generation backend (default: from config.json)",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    config = get_config()

    # -- Logging --
    logger = setup_logging(
        log_file=PROJECT_ROOT / "pipeline.log",
        level="INFO",
    )
    logger = logging.getLogger("pipeline.main")

    # -- Account managers --
    grok_account_mgr = AccountManager(PROJECT_ROOT / "credentials")
    arena_account_mgr = ArenaAccountManager(PROJECT_ROOT / "credentials")

    # Determine backend
    backend = args.backend or config.get("video_backend", "arena")

    # -- Auth mode --
    if args.auth:
        if backend == "arena":
            gen = ArenaVideoGenerator(
                profile_name=args.profile or config.get("arena_profile", "arena_default"),
                headless=False,
                arena_url=config.get("arena_url", "https://arena.ai"),
                cdp_host=config.get("cdp_host", "127.0.0.1"),
                cdp_port=config.get("cdp_port", 9222),
            )
            gen.authenticate()
        elif backend == "chrome":
            gen = ChromeVideoGenerator(
                profile_name=args.profile or config.get("chrome_profile", "grok_default"),
                headless=False,
                grok_url=config.get("grok_url", "https://grok.com"),
                cdp_host=config.get("cdp_host", "127.0.0.1"),
                cdp_port=config.get("cdp_port", 9222),
            )
            gen.authenticate()
        else:
            logger.error("--auth only works with arena or chrome backend (current: %s)", backend)
            sys.exit(1)
        return

    # -- Auto-create accounts mode --
    if args.auto_create_accounts > 0:
        if backend == "arena":
            gen = ArenaVideoGenerator(
                profile_name=args.profile or config.get("arena_profile", "arena_default"),
                headless=False,
                arena_url=config.get("arena_url", "https://arena.ai"),
                timeout=config.get("generation_timeout", 300),
                max_retries=config.get("max_retries", 3),
                download_dir=str(CLIPS_DIR),
                cdp_host=config.get("cdp_host", "127.0.0.1"),
                cdp_port=config.get("cdp_port", 9222),
                docker_chrome=config.get("docker_chrome", False),
            )
            created = []
            try:
                bootstrapper = ArenaAccountBootstrapper(arena_account_mgr, gen)
                created = bootstrapper.bootstrap_accounts(args.auto_create_accounts)
            finally:
                gen.stop_browser()

            logger.info(
                "Auto account bootstrap finished: %d/%d Arena accounts created",
                len(created),
                args.auto_create_accounts,
            )
        elif backend == "chrome":
            gen = ChromeVideoGenerator(
                profile_name=args.profile or config.get("chrome_profile", "grok_default"),
                headless=False,
                grok_url=config.get("grok_url", "https://grok.com"),
                timeout=config.get("generation_timeout", 300),
                max_retries=config.get("max_retries", 3),
                download_dir=str(CLIPS_DIR),
                cdp_host=config.get("cdp_host", "127.0.0.1"),
                cdp_port=config.get("cdp_port", 9222),
                docker_chrome=config.get("docker_chrome", False),
            )
            created = []
            try:
                bootstrapper = GrokAccountBootstrapper(grok_account_mgr, gen)
                created = bootstrapper.bootstrap_accounts(args.auto_create_accounts)
            finally:
                gen.stop_browser()

            logger.info(
                "Auto account bootstrap finished: %d/%d Grok accounts created",
                len(created),
                args.auto_create_accounts,
            )
        else:
            logger.error("--auto-create-accounts only works with arena or chrome backend")
            sys.exit(1)

        if created:
            logger.info("Created accounts: %s", ", ".join(created))
        return

    # -- Select account manager based on backend --
    if backend == "arena":
        account_mgr = arena_account_mgr
    else:
        account_mgr = grok_account_mgr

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

    # -- Generator --
    logger.info("Using video backend: %s", backend)

    # Use appropriate profile based on backend
    if backend == "arena":
        profile_name = args.profile or config.get("arena_profile", "arena_default")
        headless = args.headless or config.get("arena_headless", False)
    else:
        profile_name = args.profile or config.get("chrome_profile", "grok_default")
        headless = args.headless or config.get("chrome_headless", False)

    generator = create_video_generator(
        backend=backend,
        profile_name=profile_name,
        headless=headless,
        download_dir=str(CLIPS_DIR),
    )

    # -- Generate --
    try:
        generator.start_browser()

        current_account = account_mgr.get_current_account()
        if current_account and current_account.cookies:
            if generator.apply_account_cookies(current_account.cookies):
                logger.info("Using saved account: %s", current_account.name)
            else:
                logger.warning("Failed to apply cookies for account '%s'", current_account.name)
        elif account_mgr.account_count() > 0:
            logger.warning("Accounts exist but current account has no cookies")
        else:
            logger.info("No saved accounts found; using profile session auth")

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
                        existing_paths = [
                            p.strip() for p in existing_clip.frame_path.split(",")
                            if p.strip() and Path(p.strip()).exists()
                        ]
                        last_frame_paths = existing_paths[-1:] if existing_paths else []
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
                    valid_ref = [p for p in last_frame_paths if Path(p).exists()]
                    ref_frames = valid_ref[-1:] if valid_ref else []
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
                result = None
                rotation_attempts = 0
                max_rotation_attempts = max(1, account_mgr.account_count())
                while True:
                    result = generator.generate_clip(
                        prompt_text=grok_prompt,
                        output_path=clip_path,
                        reference_frames=ref_frames if ref_frames else None,
                        clip_duration=clip_plan.duration,
                    )

                    if not result.rate_limited:
                        break

                    clip_log.warning("Rate-limited on %s", clip_id)
                    if account_mgr.account_count() <= 1:
                        break

                    rotation_attempts += 1
                    if rotation_attempts > max_rotation_attempts:
                        clip_log.warning("No more accounts available to rotate for %s", clip_id)
                        break

                    if not account_mgr.mark_rate_limited():
                        next_account = account_mgr.wait_for_available_account()
                    else:
                        next_account = account_mgr.get_current_account()

                    if not next_account or not next_account.cookies:
                        clip_log.warning("Rotation selected no valid account")
                        break

                    applied = generator.apply_account_cookies(next_account.cookies)
                    if not applied:
                        clip_log.warning("Failed applying rotated account '%s'", next_account.name)
                        break

                    clip_log.info("Rotated to account '%s' and retrying %s", next_account.name, clip_id)

                if result.success:
                    # Extract key frames for continuity
                    extracted_frames = extract_key_frames(
                        clip_path, output_dir=frame_dir
                    )
                    only_last = [str(f) for f in extracted_frames if Path(f).exists()]
                    last_frame_paths = only_last[-1:] if only_last else []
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
