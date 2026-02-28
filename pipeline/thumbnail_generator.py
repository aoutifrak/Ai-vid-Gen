"""
thumbnail_generator.py — Generate eye-catching thumbnails for compilations.

Creates a thumbnail by:
  1. Extracting a frame from the compiled video (or a random clip)
  2. Adding text overlay (headline) with bold styling
  3. Saving to the thumbnails directory

Also tracks which thumbnails have been used.
"""

import os
import re
import random
import logging
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageEnhance

from pipeline.config import THUMBNAIL_DIR, OUTPUT_WIDTH, OUTPUT_HEIGHT

logger = logging.getLogger(__name__)

# Preferred fonts for thumbnails (bold, impact-style)
_FONT_PATHS = [
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
]


def _find_font(size: int = 60) -> ImageFont.FreeTypeFont:
    """Find the best available bold font."""
    for fp in _FONT_PATHS:
        if os.path.exists(fp):
            try:
                return ImageFont.truetype(fp, size)
            except Exception:
                continue
    # Fallback to default
    return ImageFont.load_default()


def _extract_frame(video_path: str, time_offset: float = 5.0) -> str | None:
    """
    Extract a single frame from a video using ffmpeg.
    Returns the path to the extracted frame image.
    """
    output_path = str(THUMBNAIL_DIR / f"_frame_temp_{random.randint(1000,9999)}.jpg")
    try:
        # Get video duration first
        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", video_path],
            capture_output=True, text=True, timeout=15,
        )
        duration = float(probe.stdout.strip()) if probe.stdout.strip() else 30.0

        # Pick a frame from a visually interesting part (10-30% into the video)
        seek_time = min(time_offset, duration * 0.2)
        if seek_time < 1:
            seek_time = 1

        cmd = [
            "ffmpeg", "-y",
            "-ss", str(seek_time),
            "-i", video_path,
            "-vframes", "1",
            "-q:v", "2",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0 and os.path.exists(output_path):
            return output_path
    except Exception as e:
        logger.debug("Frame extraction failed: %s", e)

    return None


def _wrap_text(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    """Word-wrap text to fit within max_width pixels."""
    words = text.split()
    lines = []
    current_line = ""

    for word in words:
        test_line = f"{current_line} {word}".strip()
        bbox = font.getbbox(test_line)
        text_width = bbox[2] - bbox[0]
        if text_width <= max_width:
            current_line = test_line
        else:
            if current_line:
                lines.append(current_line)
            current_line = word

    if current_line:
        lines.append(current_line)

    return lines if lines else [text]


def generate_thumbnail(
    video_path: str,
    headline: str,
    run_number: int,
    clip_paths: list[str] | None = None,
) -> str | None:
    """
    Generate a thumbnail image for the compilation video.

    Strategy:
      1. Extract a frame from the video (or a random clip)
      2. Darken/blur slightly for text readability
      3. Add bold headline text with outline/shadow
      4. Save as JPEG

    Args:
        video_path: Path to the final compiled video
        headline: The video headline text
        run_number: Pipeline run number
        clip_paths: Optional list of individual clip paths for frame source

    Returns:
        Path to the generated thumbnail, or None on failure.
    """
    try:
        # Step 1: Get a background frame
        frame_path = None

        # Try extracting from the main video first
        if video_path and os.path.exists(video_path):
            frame_path = _extract_frame(video_path, time_offset=8.0)

        # Fallback: try a random clip
        if not frame_path and clip_paths:
            for cp in random.sample(clip_paths, min(3, len(clip_paths))):
                if os.path.exists(cp):
                    frame_path = _extract_frame(cp, time_offset=2.0)
                    if frame_path:
                        break

        if not frame_path:
            logger.warning("Could not extract frame for thumbnail — creating solid background")
            # Create a gradient background as fallback
            img = Image.new("RGB", (OUTPUT_WIDTH, OUTPUT_HEIGHT), (20, 20, 40))
        else:
            img = Image.open(frame_path).convert("RGB")
            # Clean up temp frame
            try:
                os.remove(frame_path)
            except OSError:
                pass

        # Resize to output resolution
        img = img.resize((OUTPUT_WIDTH, OUTPUT_HEIGHT), Image.LANCZOS)

        # Step 2: Apply slight blur + darken for text contrast
        img = img.filter(ImageFilter.GaussianBlur(radius=3))
        enhancer = ImageEnhance.Brightness(img)
        img = enhancer.enhance(0.55)  # Darken to 55%

        # Add a dark gradient overlay at center for text area
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw_overlay = ImageDraw.Draw(overlay)
        # Draw semi-transparent dark band in center
        band_top = int(OUTPUT_HEIGHT * 0.3)
        band_bottom = int(OUTPUT_HEIGHT * 0.7)
        draw_overlay.rectangle(
            [(0, band_top), (OUTPUT_WIDTH, band_bottom)],
            fill=(0, 0, 0, 120),
        )
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

        # Step 3: Add headline text with outline
        draw = ImageDraw.Draw(img)

        # Calculate font size based on resolution (aim for ~5% of height)
        font_size = max(40, int(OUTPUT_HEIGHT * 0.05))
        font = _find_font(font_size)

        # Wrap text
        max_text_width = int(OUTPUT_WIDTH * 0.85)
        lines = _wrap_text(headline, font, max_text_width)

        # Limit to 4 lines max
        if len(lines) > 4:
            lines = lines[:4]
            lines[-1] = lines[-1][:30] + "..."

        # Calculate total text height
        line_height = int(font_size * 1.3)
        total_text_height = len(lines) * line_height

        # Center vertically
        y_start = (OUTPUT_HEIGHT - total_text_height) // 2

        # Draw each line with outline (for readability)
        outline_color = (0, 0, 0)
        text_color = (255, 255, 255)
        outline_width = max(2, font_size // 20)

        for i, line in enumerate(lines):
            bbox = font.getbbox(line)
            text_width = bbox[2] - bbox[0]
            x = (OUTPUT_WIDTH - text_width) // 2
            y = y_start + i * line_height

            # Draw outline
            for dx in range(-outline_width, outline_width + 1):
                for dy in range(-outline_width, outline_width + 1):
                    if dx != 0 or dy != 0:
                        draw.text((x + dx, y + dy), line, font=font, fill=outline_color)

            # Draw text
            draw.text((x, y), line, font=font, fill=text_color)

        # Step 4: Save thumbnail
        thumbnail_name = f"thumbnail_run_{run_number:04d}.jpg"
        thumbnail_path = str(THUMBNAIL_DIR / thumbnail_name)
        img.save(thumbnail_path, "JPEG", quality=92)

        logger.info("🖼️  Thumbnail generated: %s", thumbnail_path)
        return thumbnail_path

    except Exception as e:
        logger.exception("Thumbnail generation failed: %s", e)
        return None


def get_unused_thumbnail() -> str | None:
    """
    Find an unused thumbnail from the thumbnails directory.
    Searches ALL .jpg files (including scraped YouTube Shorts thumbnails).
    Returns path to the first unused thumbnail, or None.
    """
    used_file = THUMBNAIL_DIR / "_used_thumbnails.txt"
    used = set()
    if used_file.exists():
        used = set(used_file.read_text().strip().splitlines())

    import random
    all_thumbs = [f for f in sorted(THUMBNAIL_DIR.glob("*.jpg"))
                  if str(f) not in used and f.name != "_used_thumbnails.txt"]
    if all_thumbs:
        # Pick a random unused thumbnail for variety
        chosen = random.choice(all_thumbs)
        return str(chosen)

    return None


def mark_thumbnail_used(thumbnail_path: str) -> None:
    """Mark a thumbnail as used so it won't be reused."""
    used_file = THUMBNAIL_DIR / "_used_thumbnails.txt"
    with open(used_file, "a", encoding="utf-8") as f:
        f.write(thumbnail_path + "\n")
    logger.debug("Thumbnail marked as used: %s", thumbnail_path)
