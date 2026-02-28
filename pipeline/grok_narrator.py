"""
grok_narrator.py — Generate narration audio via Grok's chat TTS.

Uses the existing Chrome CDP browser session to:
  1. Open Grok chat in a new tab
  2. Send the narration text
  3. Wait for the response
  4. Click "Read aloud" on the response to trigger TTS
  5. Intercept the audio stream and save it as an MP3 file

The overlay_narration_on_clip function from tts_narrator is reused
for the final ffmpeg mixing step.
"""

import time
import json
import base64
import logging
import subprocess
import re
from pathlib import Path
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from pipeline.camufox_video_generator import CamufoxVideoGenerator

logger = logging.getLogger(__name__)

# ── Timeout constants ────────────────────────────────────────────────
RESPONSE_TIMEOUT = 90       # Max seconds to wait for Grok chat response
AUDIO_TIMEOUT = 120         # Max seconds to wait for audio to finish
AUDIO_POLL_INTERVAL = 2     # Seconds between audio download checks


class GrokNarrator:
    """Generate narration audio using Grok's chat Read-Aloud TTS."""

    def __init__(self, generator: "CamufoxVideoGenerator"):
        """
        Args:
            generator: An already-started CamufoxVideoGenerator with a
                       live browser context (generator._ctx must exist).
        """
        self._gen = generator
        self._chat_page = None

    def _ensure_chat_page(self):
        """Open a dedicated Grok chat tab if we don't have one."""
        if self._chat_page and not self._chat_page.is_closed():
            return
        ctx = self._gen._ctx
        if not ctx:
            raise RuntimeError("Browser context not available — call generator.start_browser() first")
        self._chat_page = ctx.new_page()
        logger.info("Opened new tab for Grok narration chat")

    def close(self):
        """Close the chat page."""
        if self._chat_page and not self._chat_page.is_closed():
            try:
                self._chat_page.close()
            except Exception:
                pass
        self._chat_page = None

    def generate_narration(
        self,
        text: str,
        output_path: str | Path,
        language_hint: str = "",
        timeout: int = AUDIO_TIMEOUT,
    ) -> Optional[Path]:
        """
        Generate TTS narration audio via Grok chat.

        Steps:
          1. Navigate to grok.com (new conversation)
          2. Send a prompt asking Grok to read the text aloud
          3. Wait for Grok's text response to complete
          4. Click "Read aloud" / speaker icon on the response
          5. Intercept the audio blob and save as MP3

        Args:
            text: The narration text to read aloud.
            output_path: Where to save the audio (.mp3).
            language_hint: Optional hint like "Arabic" for the prompt.
            timeout: Max seconds for audio generation.

        Returns:
            Path to saved audio file, or None on failure.
        """
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if not text or not text.strip():
            logger.warning("Empty narration text — skipping")
            return None

        try:
            self._ensure_chat_page()
            page = self._chat_page

            # ── 1. Navigate to Grok chat (new conversation) ──────
            grok_url = self._gen.grok_url.rstrip("/")
            page.goto(grok_url, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(3)

            # Handle Cloudflare if present
            self._gen._wait_for_cloudflare(page)

            # ── 2. Set up audio interception ─────────────────────
            # We'll intercept network requests for audio blobs
            audio_data = {"chunks": [], "url": None, "done": False}

            def handle_response(response):
                """Capture audio responses from Grok's TTS endpoint."""
                url = response.url
                ct = response.headers.get("content-type", "")
                if any(x in ct for x in ["audio/", "application/octet-stream"]) and \
                   any(x in url for x in ["tts", "audio", "speech", "voice"]):
                    try:
                        body = response.body()
                        if body and len(body) > 1000:
                            audio_data["chunks"].append(body)
                            audio_data["url"] = url
                            logger.debug("Captured audio chunk: %d bytes from %s",
                                        len(body), url[:80])
                    except Exception:
                        pass

            page.on("response", handle_response)

            # ── 3. Type and send the narration prompt ────────────
            lang_instruction = f" in {language_hint}" if language_hint else ""
            # We ask Grok to just repeat the text so it generates a clean response
            # that we can then "Read aloud"
            prompt = text

            # Find the chat input
            input_sel = None
            for sel in [
                '[contenteditable="true"]',
                'textarea',
                'div[role="textbox"]',
            ]:
                try:
                    el = page.wait_for_selector(sel, timeout=15_000)
                    if el:
                        input_sel = sel
                        break
                except Exception:
                    continue

            if not input_sel:
                logger.error("Chat input not found on Grok page")
                return None

            # Click to focus and type
            inp = page.query_selector(input_sel)
            inp.click()
            time.sleep(0.5)

            # Type character by character for TipTap compatibility
            page.keyboard.type(prompt, delay=10)
            time.sleep(0.5)

            # Submit
            submitted = False
            for sel in [
                'button[aria-label="Submit"]',
                'button[type="submit"]',
                'button[aria-label="Send"]',
                'button:has-text("Send")',
            ]:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click()
                        submitted = True
                        logger.info("Narration prompt submitted to Grok chat")
                        break
                except Exception:
                    continue

            if not submitted:
                page.keyboard.press("Enter")
                logger.info("Narration prompt submitted via Enter")

            time.sleep(3)

            # ── 4. Wait for Grok's response to finish ────────────
            response_ready = self._wait_for_response(page)
            if not response_ready:
                logger.error("Grok chat did not produce a response in time")
                return None

            # ── 5. Click "Read aloud" / speaker icon ─────────────
            clicked = self._click_read_aloud(page)
            if not clicked:
                logger.error("Could not find 'Read aloud' button")
                return None

            logger.info("Clicked 'Read aloud' — waiting for audio...")

            # ── 6. Wait for audio to be captured ─────────────────
            audio_bytes = self._wait_for_audio(page, audio_data, output_path, timeout)
            if audio_bytes:
                output_path.write_bytes(audio_bytes)
                size_kb = len(audio_bytes) / 1024
                logger.info("Grok narration saved: %s (%.1f KB)", output_path.name, size_kb)
                return output_path

            # ── Fallback: try to capture via blob URL ────────────
            audio_bytes = self._try_capture_audio_blob(page, output_path)
            if audio_bytes:
                output_path.write_bytes(audio_bytes)
                size_kb = len(audio_bytes) / 1024
                logger.info("Grok narration saved (blob): %s (%.1f KB)", output_path.name, size_kb)
                return output_path

            logger.error("Failed to capture Grok narration audio")
            return None

        except Exception as e:
            logger.error("Grok narration error: %s", e)
            return None
        finally:
            # Navigate away to reset state for next narration
            try:
                if self._chat_page and not self._chat_page.is_closed():
                    page.remove_listener("response", handle_response)
            except Exception:
                pass

    def _wait_for_response(self, page, timeout: int = RESPONSE_TIMEOUT) -> bool:
        """Wait for Grok's chat response to finish streaming."""
        start = time.time()

        # Wait for at least one response message to appear
        for _ in range(timeout):
            time.sleep(1)
            if time.time() - start > timeout:
                break
            try:
                # Look for response message containers
                # Grok uses message-row with data-message-role="assistant"
                msgs = page.query_selector_all(
                    '[data-message-role="assistant"], '
                    '.message-content, '
                    '[class*="response"], '
                    '[class*="assistant"]'
                )
                if msgs and len(msgs) > 0:
                    # Check if streaming is done — look for the action buttons
                    # (Read aloud, Copy, etc.) which appear after response completes
                    actions = page.query_selector_all(
                        'button[aria-label*="Read aloud"], '
                        'button[aria-label*="read aloud"], '
                        'button[aria-label*="Listen"], '
                        'button[aria-label*="listen"], '
                        'button[aria-label*="Speaker"], '
                        'button[aria-label*="speaker"], '
                        '[data-testid*="read-aloud"], '
                        '[data-testid*="tts"], '
                        'button svg path[d*="M3 9v6h4l5 5V4L7"]'  # speaker icon SVG
                    )
                    if actions and len(actions) > 0:
                        logger.info("Grok response complete (%.0fs)", time.time() - start)
                        time.sleep(1)  # Brief pause for UI settle
                        return True

                    # Also check if copy button appeared (response finished)
                    copy_btns = page.query_selector_all(
                        'button[aria-label*="Copy"], '
                        'button[aria-label*="copy"]'
                    )
                    if copy_btns and len(copy_btns) > 0:
                        logger.info("Grok response complete (copy btn) (%.0fs)", time.time() - start)
                        time.sleep(2)
                        return True

            except Exception:
                continue

        logger.warning("Grok response wait timed out after %ds", timeout)
        # Return True anyway — the response might be done but we can't detect it
        return True

    def _click_read_aloud(self, page) -> bool:
        """Find and click the Read Aloud / speaker button."""
        selectors = [
            'button[aria-label*="Read aloud"]',
            'button[aria-label*="read aloud"]',
            'button[aria-label*="Listen"]',
            'button[aria-label*="listen"]',
            'button[aria-label*="Speaker"]',
            '[data-testid*="read-aloud"]',
            '[data-testid*="tts"]',
        ]

        # Try direct selectors first
        for sel in selectors:
            try:
                btns = page.query_selector_all(sel)
                for btn in btns:
                    if btn.is_visible():
                        btn.click()
                        logger.info("Clicked Read Aloud: %s", sel)
                        time.sleep(2)
                        return True
            except Exception:
                continue

        # Try finding speaker icon by SVG path (common speaker icon)
        try:
            result = page.evaluate("""() => {
                // Look for buttons containing speaker SVG icons
                const buttons = document.querySelectorAll('button');
                for (const btn of buttons) {
                    const svg = btn.querySelector('svg');
                    if (!svg) continue;
                    const paths = svg.querySelectorAll('path');
                    for (const p of paths) {
                        const d = p.getAttribute('d') || '';
                        // Common speaker icon path patterns
                        if (d.includes('M3 9v6h4l5 5V4') ||
                            d.includes('M11 5L6 9H2v6h4l5 4') ||
                            d.includes('speaker') ||
                            d.includes('volume') ||
                            d.includes('M14.667')) {
                            btn.click();
                            return true;
                        }
                    }
                    // Check aria/title attributes
                    const label = (btn.getAttribute('aria-label') || '') +
                                  (btn.getAttribute('title') || '') +
                                  (btn.textContent || '');
                    const lower = label.toLowerCase();
                    if (lower.includes('read aloud') || lower.includes('listen') ||
                        lower.includes('speak') || lower.includes('audio') ||
                        lower.includes('tts')) {
                        btn.click();
                        return true;
                    }
                }
                return false;
            }""")
            if result:
                logger.info("Clicked Read Aloud via JS evaluation")
                time.sleep(2)
                return True
        except Exception as e:
            logger.debug("JS speaker button search failed: %s", e)

        return False

    def _wait_for_audio(self, page, audio_data: dict, output_path: Path,
                        timeout: int) -> Optional[bytes]:
        """Wait for audio data to be captured via network interception."""
        start = time.time()

        while time.time() - start < timeout:
            time.sleep(AUDIO_POLL_INTERVAL)

            if audio_data["chunks"]:
                # Wait a bit more for all chunks
                time.sleep(3)
                # Check if more chunks arrived
                prev_count = len(audio_data["chunks"])
                time.sleep(2)
                if len(audio_data["chunks"]) == prev_count:
                    # No new chunks — audio is complete
                    all_audio = b"".join(audio_data["chunks"])
                    if len(all_audio) > 1000:
                        return all_audio

            # Check if audio is playing via Web Audio API
            try:
                is_playing = page.evaluate("""() => {
                    const audios = document.querySelectorAll('audio');
                    for (const a of audios) {
                        if (!a.paused && a.duration > 0) return true;
                    }
                    return false;
                }""")
                if is_playing:
                    logger.debug("Audio is playing, waiting for completion...")
                    # Wait for it to finish
                    for _ in range(int(timeout / 2)):
                        time.sleep(1)
                        still_playing = page.evaluate("""() => {
                            const audios = document.querySelectorAll('audio');
                            for (const a of audios) {
                                if (!a.paused) return true;
                            }
                            return false;
                        }""")
                        if not still_playing:
                            break
                    # Try to get the audio source
                    return self._extract_audio_from_elements(page)
            except Exception:
                pass

        return None

    def _extract_audio_from_elements(self, page) -> Optional[bytes]:
        """Extract audio data from <audio> elements on the page."""
        try:
            audio_src = page.evaluate("""() => {
                const audios = document.querySelectorAll('audio');
                for (const a of audios) {
                    if (a.src && a.src.startsWith('blob:')) return a.src;
                    if (a.src && a.src.startsWith('http')) return a.src;
                    const source = a.querySelector('source');
                    if (source && source.src) return source.src;
                }
                return null;
            }""")

            if not audio_src:
                return None

            if audio_src.startswith("blob:"):
                return self._download_blob_url(page, audio_src)
            elif audio_src.startswith("http"):
                return self._download_audio_url(page, audio_src)

        except Exception as e:
            logger.debug("Audio element extraction failed: %s", e)

        return None

    def _try_capture_audio_blob(self, page, output_path: Path) -> Optional[bytes]:
        """Last-resort: try to find and download audio blob from the page."""
        try:
            # Look for any audio element that appeared
            result = page.evaluate("""() => {
                const audios = document.querySelectorAll('audio');
                const results = [];
                for (const a of audios) {
                    results.push({
                        src: a.src || '',
                        paused: a.paused,
                        duration: a.duration || 0,
                    });
                }
                return results;
            }""")

            for info in (result or []):
                src = info.get("src", "")
                dur = info.get("duration", 0)
                if src and dur > 0.5:
                    if src.startswith("blob:"):
                        return self._download_blob_url(page, src)
                    elif src.startswith("http"):
                        return self._download_audio_url(page, src)

        except Exception as e:
            logger.debug("Blob capture failed: %s", e)

        return None

    def _download_blob_url(self, page, blob_url: str) -> Optional[bytes]:
        """Download a blob: URL by converting it to base64 in the browser."""
        try:
            b64 = page.evaluate("""async (blobUrl) => {
                const response = await fetch(blobUrl);
                const blob = await response.blob();
                return new Promise((resolve) => {
                    const reader = new FileReader();
                    reader.onloadend = () => {
                        const b64 = reader.result.split(',')[1];
                        resolve(b64);
                    };
                    reader.readAsDataURL(blob);
                });
            }""", blob_url)
            if b64:
                return base64.b64decode(b64)
        except Exception as e:
            logger.debug("Blob download failed: %s", e)
        return None

    def _download_audio_url(self, page, url: str) -> Optional[bytes]:
        """Download audio from a regular HTTP URL via the browser."""
        try:
            b64 = page.evaluate("""async (url) => {
                const response = await fetch(url);
                const blob = await response.blob();
                return new Promise((resolve) => {
                    const reader = new FileReader();
                    reader.onloadend = () => {
                        const b64 = reader.result.split(',')[1];
                        resolve(b64);
                    };
                    reader.readAsDataURL(blob);
                });
            }""", url)
            if b64:
                return base64.b64decode(b64)
        except Exception as e:
            logger.debug("Audio URL download failed: %s", e)
        return None


def generate_narration_with_grok(
    generator: "CamufoxVideoGenerator",
    text: str,
    output_path: str | Path,
    language_hint: str = "",
    timeout: int = AUDIO_TIMEOUT,
) -> Optional[Path]:
    """
    Convenience function: generate narration audio via Grok TTS.

    Args:
        generator: A started CamufoxVideoGenerator instance.
        text: Narration text.
        output_path: Where to save the audio (.mp3).
        language_hint: e.g. "Arabic", "English".
        timeout: Max seconds to wait.

    Returns:
        Path to the audio file, or None on failure.
    """
    narrator = GrokNarrator(generator)
    try:
        return narrator.generate_narration(text, output_path, language_hint, timeout)
    finally:
        narrator.close()


def generate_all_narrations(
    generator: "CamufoxVideoGenerator",
    scene_narrations: list[tuple[int, str]],
    output_dir: str | Path,
    language_hint: str = "",
) -> list[Path]:
    """
    Generate narration audio for multiple scenes via Grok.

    Args:
        generator: A started CamufoxVideoGenerator.
        scene_narrations: List of (scene_id, narration_text) tuples.
        output_dir: Directory to save per-scene audio files.
        language_hint: e.g. "Arabic".

    Returns:
        List of paths to generated audio files (in order).
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    narrator = GrokNarrator(generator)
    results = []

    try:
        for scene_id, text in scene_narrations:
            if not text or not text.strip():
                logger.warning("Scene %d has no narration — skipping", scene_id)
                continue

            audio_path = output_dir / f"narration_scene{scene_id:02d}.mp3"
            result = narrator.generate_narration(
                text=text,
                output_path=audio_path,
                language_hint=language_hint,
            )
            if result:
                results.append(result)
                logger.info("Scene %d narration: %s", scene_id, result.name)
            else:
                logger.warning("Scene %d narration failed", scene_id)
    finally:
        narrator.close()

    return results


def concatenate_audio_files(
    audio_files: list[Path],
    output_path: str | Path,
    gap_seconds: float = 0.3,
) -> Optional[Path]:
    """
    Concatenate multiple audio files with optional gaps between them.

    Uses ffmpeg concat filter with silence gaps.

    Args:
        audio_files: Ordered list of audio file paths.
        output_path: Where to save the concatenated audio.
        gap_seconds: Silence gap between clips in seconds.

    Returns:
        Path to concatenated audio, or None on failure.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if not audio_files:
        logger.error("No audio files to concatenate")
        return None

    if len(audio_files) == 1:
        # Just copy the single file
        import shutil
        shutil.copy2(audio_files[0], output_path)
        return output_path

    # Build ffmpeg concat with silence gaps
    # Create a concat list file
    list_file = output_path.with_suffix(".concat.txt")
    silence_file = output_path.with_suffix(".silence.mp3")

    # Generate a silence file for gaps
    if gap_seconds > 0:
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi",
            "-i", f"anullsrc=r=44100:cl=mono",
            "-t", str(gap_seconds),
            "-c:a", "libmp3lame",
            "-b:a", "128k",
            str(silence_file),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=10)
        except Exception:
            gap_seconds = 0  # Skip gaps if silence generation fails

    with open(list_file, "w") as f:
        for i, audio in enumerate(audio_files):
            f.write(f"file '{audio.resolve()}'\n")
            if gap_seconds > 0 and i < len(audio_files) - 1:
                f.write(f"file '{silence_file.resolve()}'\n")

    cmd = [
        "ffmpeg", "-y",
        "-f", "concat", "-safe", "0",
        "-i", str(list_file),
        "-c:a", "libmp3lame",
        "-b:a", "192k",
        str(output_path),
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            logger.error("Audio concatenation failed: %s", result.stderr[-300:])
            return None
    except subprocess.TimeoutExpired:
        logger.error("Audio concatenation timed out")
        return None
    finally:
        # Cleanup temp files
        for f in [list_file, silence_file]:
            try:
                f.unlink()
            except Exception:
                pass

    if output_path.exists() and output_path.stat().st_size > 0:
        logger.info("Concatenated %d audio files: %s (%.1f KB)",
                    len(audio_files), output_path.name,
                    output_path.stat().st_size / 1024)
        return output_path

    return None
