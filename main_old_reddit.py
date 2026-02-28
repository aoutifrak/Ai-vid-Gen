#!/usr/bin/env python3
"""
main.py — Reddit Compilation Video Pipeline

Fully automated daily pipeline:
  1. Fetch viral video posts from Reddit (public JSON, no API key)
  2. Filter: ≥5k upvotes, not NSFW, not reused
  3. Download & normalise clips via yt-dlp + ffmpeg
  4. Use Reddit post titles as narration (TTS reads the title at clip start)
  5. Generate compilation headline from template
  6. Assemble final compilation with intro, title narration, outro
  7. Save to output/ and update the JSON database

Usage:
    python main.py                # Run the full pipeline
    python main.py --dry-run      # Fetch & filter only, no downloads
"""

import sys
import time
import json
import argparse
import logging
from datetime import datetime

# ---------------------------------------------------------------------------
# Setup logging FIRST (before importing pipeline modules that use it)
# ---------------------------------------------------------------------------
from pipeline.config import LOG_LEVEL, LOG_FILE, PROJECT_ROOT, DATA_DIR, LOOP_DELAY_SECONDS

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("pipeline")

# Now import pipeline modules
from pipeline.config import (
    TARGET_DURATION_SECONDS, MIN_CLIP_DURATION,
    YOUTUBE_ENABLED, YOUTUBE_CHANNEL, YOUTUBE_PRIVACY,
    TIKTOK_ENABLED, TIKTOK_ACCOUNT,
    FACEBOOK_ENABLED, FACEBOOK_PAGE,
)
from pipeline.reddit_fetcher import fetch_all_videos
from pipeline.video_downloader import download_and_prepare
from pipeline.tts_engine import generate_narration_audio
from pipeline.video_assembler import assemble_compilation
from pipeline.db_manager import mark_video_used, log_run, get_run_count
from pipeline.ai_headline import generate_ai_headline
from pipeline.translator import (
    translate_numbered_narration,
    translate_intro,
    translate_outro,
    is_translation_enabled,
)
from pipeline.thumbnail_generator import (
    generate_thumbnail,
    get_unused_thumbnail,
    mark_thumbnail_used,
)

# Try to import uploaders (may not be available if Camoufox is missing)
try:
    from pipeline.youtube_uploader import YouTubeManager
    HAS_YOUTUBE = True
except ImportError:
    HAS_YOUTUBE = False
    YouTubeManager = None

try:
    from pipeline.tiktok_uploader import TikTokManager
    HAS_TIKTOK = True
except ImportError:
    HAS_TIKTOK = False
    TikTokManager = None

try:
    from pipeline.facebook_uploader import FacebookManager
    HAS_FACEBOOK = True
except ImportError:
    HAS_FACEBOOK = False
    FacebookManager = None


# ---------------------------------------------------------------------------
# Headline templates — no AI needed
# ---------------------------------------------------------------------------
_HEADLINE_TEMPLATES = [
    "{n} Best Shocking Moments Caught on Camera",
    "{n} Unbelievable Moments You Have to See",
    "{n} Viral Moments That Broke the Internet",
    "{n} Insane Moments You Won't Believe Are Real",
    "{n} Times the Internet Was Pure Gold",
    "{n} Moments That Had Everyone Talking",
    "{n} Most Unexpected Moments Ever",
    "{n} Wild Moments Caught on Video",
]


def _generate_headline(clip_count: int, run_number: int) -> str:
    """Pick a headline from templates — rotates each run, no AI needed."""
    template = _HEADLINE_TEMPLATES[run_number % len(_HEADLINE_TEMPLATES)]
    return template.format(n=clip_count)


def _save_titles(clips: list[dict], headline: str, output_path: str):
    """Save all clip titles to a JSON file for reference / thumbnails."""
    titles_data = {
        "headline": headline,
        "clip_count": len(clips),
        "clips": [
            {
                "index": i + 1,
                "post_id": c.get("post_id", ""),
                "title": c.get("title", ""),
                "subreddit": c.get("subreddit", ""),
                "upvotes": c.get("upvotes", 0),
                "duration": c.get("clip_duration", 0),
            }
            for i, c in enumerate(clips)
        ],
    }
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(titles_data, f, indent=2, ensure_ascii=False)
    logger.info("Titles saved to: %s", output_path)


def parse_args():
    parser = argparse.ArgumentParser(description="Reddit Compilation Video Pipeline")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and filter videos only — don't download or render.",
    )
    parser.add_argument(
        "--max-clips",
        type=int,
        default=0,
        help="Override: max number of clips to include (0 = fill to target duration).",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="Run the pipeline in an infinite loop (nonstop mode).",
    )
    parser.add_argument(
        "--delay",
        type=int,
        default=0,
        help="Override seconds between runs in loop mode (0 = use LOOP_DELAY from .env).",
    )
    return parser.parse_args()


def run_once(args) -> bool:
    """
    Execute a single pipeline run.
    Returns True on success, False on failure (so loop mode can continue).
    """
    start_time = time.time()
    run_number = get_run_count() + 1

    logger.info("=" * 70)
    logger.info("REDDIT COMPILATION PIPELINE — Run #%d", run_number)
    logger.info("Date: %s", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    logger.info("Target duration: %d seconds (~%.0f min)", TARGET_DURATION_SECONDS, TARGET_DURATION_SECONDS / 60)
    logger.info("=" * 70)

    # ==================================================================
    # PHASE 1: Fetch videos from Reddit
    # ==================================================================
    logger.info("\n📡 PHASE 1: Fetching videos from Reddit ...")
    all_posts = fetch_all_videos()

    if not all_posts:
        logger.warning("No eligible video posts found for this run.")
        return False

    logger.info("Found %d eligible posts (sorted by upvotes).", len(all_posts))

    if args.dry_run:
        logger.info("\n--- DRY RUN: Top 20 posts ---")
        for i, p in enumerate(all_posts[:20], 1):
            logger.info(
                "  %2d. [%6d⬆] r/%-20s %s",
                i, p["upvotes"], p["subreddit"], p["title"][:60],
            )
        logger.info("Dry run complete. %d posts found.", len(all_posts))
        return True

    # ==================================================================
    # PHASE 2: Download & prepare clips
    # ==================================================================
    logger.info("\n📥 PHASE 2: Downloading and preparing clips ...")
    prepared_clips = []
    total_duration = 0.0

    for i, post in enumerate(all_posts):
        # Stop once we have enough footage
        if total_duration >= TARGET_DURATION_SECONDS:
            logger.info("Reached target duration (%.0fs). Stopping downloads.", total_duration)
            break
        if args.max_clips and len(prepared_clips) >= args.max_clips:
            break

        logger.info("\n[%d/%d] Processing: %s", i + 1, len(all_posts), post["title"][:60])

        result = download_and_prepare(post)
        if result is None:
            logger.warning("  Skipped (download/normalise failed).")
            continue

        clip_dur = result.get("clip_duration", 0)
        if clip_dur < MIN_CLIP_DURATION:
            logger.warning("  Skipped (too short: %.1fs).", clip_dur)
            continue

        prepared_clips.append(result)
        total_duration += clip_dur
        logger.info("  ✓ Added clip (%.1fs) — Total: %.0fs / %ds",
                     clip_dur, total_duration, TARGET_DURATION_SECONDS)

        # Small delay between downloads
        time.sleep(1)

    if not prepared_clips:
        logger.warning("No clips could be downloaded for this run.")
        return False

    logger.info("\n%d clips ready (%.0fs total footage).", len(prepared_clips), total_duration)

    # ==================================================================
    # PHASE 3: Generate narration from titles (translated if LANGUAGE != en)
    # ==================================================================
    logger.info("\n🗣️  PHASE 3: Generating title narration ...")
    if is_translation_enabled():
        from pipeline.config import LANGUAGE as _LANG
        logger.info("   🌐 Translation enabled: en → %s", _LANG)

    for idx, clip in enumerate(prepared_clips, 1):
        # Use the Reddit post title as the narration text
        title = clip.get("title", "")
        # Build numbered narration text, translated if needed
        numbered_text = translate_numbered_narration(idx, title)
        clip["narration_text"] = numbered_text
        clip["clip_number"] = idx

        # Generate TTS audio that reads the narration aloud
        if title and len(title.strip()) > 5:
            audio_path = generate_narration_audio(numbered_text, clip["post_id"])
            clip["narration_path"] = audio_path
            logger.info("  [#%d] TTS: %s", idx, numbered_text[:70])
        else:
            clip["narration_path"] = None

    # ==================================================================
    # PHASE 4: Generate AI headline + save titles
    # ==================================================================
    logger.info("\n📝 PHASE 4: Generating AI headline ...")

    clip_titles = [c.get("title", "") for c in prepared_clips]
    template_headline = _generate_headline(len(prepared_clips), run_number)
    
    # Try AI headline generation; fall back to template if it fails
    ai_title, ai_hashtags = generate_ai_headline(template_headline, clip_titles)
    headline = ai_title or template_headline
    logger.info("Headline: %s", headline)
    if ai_hashtags:
        logger.info("Hashtags: %s", " ".join(f"#{h}" if not h.startswith("#") else h for h in ai_hashtags[:8]))

    # Save all titles to a JSON file for reference
    titles_file = str(DATA_DIR / f"titles_run_{run_number:04d}.json")
    _save_titles(prepared_clips, headline, titles_file)

    # Generate TTS for the headline (spoken at the very start of the video)
    # Use language-aware clip_id so cached English versions don't override translated ones
    from pipeline.config import LANGUAGE as _LANG
    intro_text = translate_intro(headline)
    intro_audio = generate_narration_audio(intro_text, f"intro_{_LANG}")
    # Short outro (translated)
    outro_text = translate_outro()
    outro_audio = generate_narration_audio(outro_text, f"outro_{_LANG}")

    # ==================================================================
    # PHASE 5: Assemble final video
    # ==================================================================
    logger.info("\n🎬 PHASE 5: Assembling compilation video ...")

    final_video = assemble_compilation(
        clips=prepared_clips,
        headline=headline,
        run_number=run_number,
        intro_narration_path=intro_audio,
        outro_narration_path=outro_audio,
    )

    if not final_video:
        logger.error("Video assembly failed!")
        return False

    # ==================================================================
    # PHASE 5b: Pick thumbnail from folder (or generate one)
    # ==================================================================
    logger.info("\n🖼️  PHASE 5b: Selecting thumbnail ...")
    thumbnail_path = get_unused_thumbnail()
    if thumbnail_path:
        logger.info("   Using existing thumbnail: %s", thumbnail_path)
    else:
        # No unused thumbnails left — generate one from the video
        logger.info("   No unused thumbnails in folder — generating from video ...")
        clip_video_paths = [c.get("local_path", "") for c in prepared_clips if c.get("local_path")]
        thumbnail_path = generate_thumbnail(
            video_path=final_video,
            headline=headline,
            run_number=run_number,
            clip_paths=clip_video_paths,
        )
    if thumbnail_path:
        logger.info("   Thumbnail: %s", thumbnail_path)
    else:
        logger.warning("   ⚠️ No thumbnail available — platforms will auto-generate")

    # ==================================================================
    # PHASE 6: Update database & save metadata
    # ==================================================================
    logger.info("\n💾 PHASE 6: Updating database ...")

    for clip in prepared_clips:
        mark_video_used(
            post_id=clip["post_id"],
            video_url=clip["video_url"],
            headline=clip.get("title", ""),
            platform="Reddit",
            duration=clip.get("clip_duration", 0),
            description=clip.get("narration_text", "")[:500],
            subreddit=clip.get("subreddit", ""),
        )

    log_run(
        headline=headline,
        output_path=final_video,
        clip_count=len(prepared_clips),
        duration=total_duration,
    )

    # ==================================================================
    # PHASE 7: Upload to YouTube and/or TikTok and/or Facebook
    # ==================================================================
    if YOUTUBE_ENABLED or TIKTOK_ENABLED or FACEBOOK_ENABLED:
        logger.info("\n📤 PHASE 7: Uploading to platforms ...")

    # YouTube upload
    if YOUTUBE_ENABLED:
        if not HAS_YOUTUBE:
            logger.warning("⚠️  YouTube uploader not available (Camoufox missing?). Skipping.")
        else:
            logger.info("\n  📺 Uploading to YouTube (%s, %s) ...", YOUTUBE_CHANNEL, YOUTUBE_PRIVACY)
            try:
                yt_mgr = YouTubeManager()
                yt_result = yt_mgr.upload_video(
                    channel=YOUTUBE_CHANNEL,
                    video_path=final_video,
                    title=headline,
                    description=f"{headline}\n\nClips: {', '.join(clip_titles[:5])}{'...' if len(clip_titles) > 5 else ''}",
                    privacy=YOUTUBE_PRIVACY,
                    thumbnail_path=thumbnail_path,
                )
                if yt_result.get("success"):
                    logger.info("  ✅ YouTube upload successful!")
                    if yt_result.get("video_id"):
                        logger.info("     Video ID: %s", yt_result["video_id"])
                    # Mark thumbnail as used after successful upload
                    if thumbnail_path:
                        mark_thumbnail_used(thumbnail_path)
                else:
                    logger.warning("  ❌ YouTube upload failed: %s", yt_result.get("error", "Unknown error"))
            except Exception as e:
                logger.exception("  💥 YouTube upload error: %s", e)

    # TikTok upload
    if TIKTOK_ENABLED:
        if not HAS_TIKTOK:
            logger.warning("⚠️  TikTok uploader not available (Camoufox missing?). Skipping.")
        else:
            logger.info("\n  🎵 Uploading to TikTok (%s) ...", TIKTOK_ACCOUNT)
            try:
                tt_mgr = TikTokManager()
                tt_result = tt_mgr.upload_video(
                    account=TIKTOK_ACCOUNT,
                    video_path=final_video,
                    description=headline,
                    hashtags=ai_hashtags if ai_hashtags else [
                        "viral", "funny", "compilation", "fyp", "amazing",
                        "incredible", "moments", "trending"
                    ],
                )
                if tt_result.get("success"):
                    logger.info("  ✅ TikTok upload successful!")
                else:
                    logger.warning("  ❌ TikTok upload failed: %s", tt_result.get("error", "Unknown error"))
            except Exception as e:
                logger.exception("  💥 TikTok upload error: %s", e)

    # Facebook upload
    if FACEBOOK_ENABLED:
        if not HAS_FACEBOOK:
            logger.warning("⚠️  Facebook uploader not available (Camoufox missing?). Skipping.")
        else:
            logger.info("\n  📘 Uploading to Facebook (%s) ...", FACEBOOK_PAGE)
            try:
                fb_mgr = FacebookManager()
                fb_result = fb_mgr.upload_video(
                    page_name=FACEBOOK_PAGE,
                    video_path=final_video,
                    title=headline,
                    description=headline,
                    hashtags=ai_hashtags if ai_hashtags else [
                        "viral", "funny", "compilation", "fyp", "amazing",
                        "incredible", "moments", "trending"
                    ],
                )
                if fb_result.get("success"):
                    logger.info("  ✅ Facebook upload successful!")
                    if fb_result.get("reel_id"):
                        logger.info("     Reel ID: %s", fb_result["reel_id"])
                        logger.info("     URL: %s", fb_result.get("url", ""))
                else:
                    logger.warning("  ❌ Facebook upload failed: %s", fb_result.get("error", "Unknown error"))
            except Exception as e:
                logger.exception("  💥 Facebook upload error: %s", e)

    # ==================================================================
    # Done!
    # ==================================================================
    elapsed = time.time() - start_time
    logger.info("\n" + "=" * 70)
    logger.info("✅ PIPELINE COMPLETE — Run #%d", run_number)
    logger.info("   Headline : %s", headline)
    logger.info("   Output   : %s", final_video)
    logger.info("   Clips    : %d", len(prepared_clips))
    logger.info("   Duration : %.0f seconds (%.1f min)", total_duration, total_duration / 60)
    logger.info("   Elapsed  : %.0f seconds (%.1f min)", elapsed, elapsed / 60)
    logger.info("=" * 70)

    # Write headline to a sidecar text file
    headline_file = final_video.replace(".mp4", "_headline.txt")
    with open(headline_file, "w", encoding="utf-8") as f:
        f.write(headline + "\n")
    logger.info("Headline saved to: %s", headline_file)

    return True


def main():
    args = parse_args()

    if not args.loop:
        # Single run mode (original behavior)
        success = run_once(args)
        if not success:
            sys.exit(1)
        return

    # ──────────────────────────────────────────────────────────────────
    # NONSTOP LOOP MODE
    # ──────────────────────────────────────────────────────────────────
    delay = args.delay if args.delay > 0 else LOOP_DELAY_SECONDS
    consecutive_failures = 0
    max_consecutive_failures = 5  # Back off after repeated failures

    logger.info("🔄 NONSTOP MODE: Pipeline will run in an infinite loop.")
    logger.info("   Delay between runs: %d seconds", delay)
    logger.info("   Press Ctrl+C to stop.\n")

    while True:
        try:
            success = run_once(args)

            if success:
                consecutive_failures = 0
                logger.info(
                    "\n⏳ Next run in %d seconds ... (Ctrl+C to stop)\n",
                    delay,
                )
                time.sleep(delay)
            else:
                consecutive_failures += 1
                backoff = min(delay * consecutive_failures, 600)  # Max 10 min
                logger.warning(
                    "\n⚠️  Run failed (%d/%d). Retrying in %d seconds ...\n",
                    consecutive_failures, max_consecutive_failures, backoff,
                )
                if consecutive_failures >= max_consecutive_failures:
                    logger.error(
                        "Too many consecutive failures (%d). "
                        "Sleeping for 10 minutes before retrying ...",
                        consecutive_failures,
                    )
                    time.sleep(600)
                    consecutive_failures = 0  # Reset after long sleep
                else:
                    time.sleep(backoff)

        except KeyboardInterrupt:
            logger.info("\n🛑 Nonstop mode interrupted by user. Goodbye!")
            break
        except Exception as e:
            consecutive_failures += 1
            logger.exception("💥 Unexpected error in run: %s", e)
            backoff = min(60 * consecutive_failures, 600)
            logger.info("Retrying in %d seconds ...", backoff)
            time.sleep(backoff)


if __name__ == "__main__":
    main()
