"""
youtube_uploader.py — Browser-based YouTube upload via Camoufox / Playwright.

Adapted from the CPA-Video project's youtube_uploader.py.
Uses Camoufox (anti-detect browser) with persistent login session
to upload videos to YouTube Studio without needing OAuth API keys.

Authentication flow:
    1. First run:  opens browser → user logs into YouTube → cookies saved
    2. Subsequent: reuses saved browser profile (no re-login needed)

Usage:
    python -m pipeline.youtube_uploader auth [channel_name]
    python -m pipeline.youtube_uploader upload <video> <title> [channel]
"""

import os
import re
import json
import time
import logging
from pathlib import Path
from dataclasses import dataclass
from typing import Optional, Dict, List, Callable

from pipeline.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# Browser availability
HAS_CAMOUFOX = False
HAS_PLAYWRIGHT = False

try:
    from camoufox.sync_api import Camoufox
    HAS_CAMOUFOX = True
except ImportError:
    pass

try:
    from playwright.sync_api import sync_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    pass

# Paths
CREDENTIALS_DIR = PROJECT_ROOT / "credentials" / "youtube"
CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
CAMOUFOX_DATA_DIR = PROJECT_ROOT / "credentials" / "camoufox_data"
CAMOUFOX_DATA_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class YTUploadOptions:
    """Options for a YouTube upload."""
    title: str
    description: str = ""
    privacy: str = "PUBLIC"  # PUBLIC, UNLISTED, PRIVATE
    tags: Optional[List[str]] = None
    video_path: Optional[str] = None
    thumbnail_path: Optional[str] = None

    def __post_init__(self):
        self.privacy = self.privacy.upper()
        if self.privacy not in ("PUBLIC", "UNLISTED", "PRIVATE"):
            self.privacy = "PUBLIC"


# ─────────────────────────────────────────────────────────────────────
# Authenticator — open browser so user can sign in once
# ─────────────────────────────────────────────────────────────────────

class YouTubeAuthenticator:
    """Open Camoufox with persistent profile for YouTube login."""

    def __init__(self, profile_name: str = "default"):
        self.profile_name = profile_name
        self.data_dir = CAMOUFOX_DATA_DIR / "youtube" / profile_name
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.marker = CREDENTIALS_DIR / f"{profile_name}.json"

    def is_authenticated(self) -> bool:
        return self.marker.exists()

    def authenticate(self) -> bool:
        """Open browser for user to log in (runs in separate thread to avoid asyncio conflicts)."""
        if not HAS_CAMOUFOX:
            logger.error("Camoufox not installed.  pip install camoufox[geoip] && camoufox fetch")
            return False

        import threading, asyncio

        result_holder = {"success": False}

        def _run_auth():
            # Force a clean asyncio event loop in this thread
            asyncio.set_event_loop(asyncio.new_event_loop())
            try:
                result_holder["success"] = self._do_authenticate()
            except Exception as e:
                logger.error("YouTube auth thread error: %s", e)

        thread = threading.Thread(target=_run_auth)
        thread.start()
        thread.join(timeout=600)  # 10 min max for user to log in
        return result_holder["success"]

    def _do_authenticate(self) -> bool:
        """Internal: open browser for login (must run in clean thread)."""
        print("\n🦊 Opening browser for YouTube login ...")
        print("   1) Log in to your YouTube / Google account")
        print("   2) Navigate to https://studio.youtube.com")
        print("   3) Close the browser when done\n")

        try:
            camoufox = Camoufox(
                headless=False,
                geoip=True,
                persistent_context=True,
                user_data_dir=str(self.data_dir),
                locale="en-US",
                i_know_what_im_doing=True,
            )
            ctx = camoufox.start()
            page = ctx.new_page()
            page.goto("https://studio.youtube.com", wait_until="domcontentloaded", timeout=60_000)

            # Wait until user closes the browser
            try:
                page.wait_for_event("close", timeout=300_000)
            except Exception:
                pass

            try:
                ctx.close()
            except Exception:
                pass

            # Save a marker so we know auth was done
            self.marker.write_text(json.dumps({
                "profile": self.profile_name,
                "data_dir": str(self.data_dir),
                "authenticated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, indent=2))
            print("✅ YouTube authentication saved.")
            return True

        except Exception as e:
            logger.error("YouTube auth failed: %s", e)
            return False


# ─────────────────────────────────────────────────────────────────────
# Uploader — reuse the persistent browser profile to upload
# ─────────────────────────────────────────────────────────────────────

class YouTubeUploader:
    """Upload a video to YouTube Studio using the persisted browser session."""

    def __init__(self, profile_name: str = "default"):
        self.profile_name = profile_name
        self.data_dir = CAMOUFOX_DATA_DIR / "youtube" / profile_name

    def upload(self, options: YTUploadOptions) -> Dict:
        """
        Upload video through the YouTube Studio web UI.
        Returns dict with keys: success, video_id, url, error.
        """
        if not HAS_CAMOUFOX:
            return {"success": False, "error": "Camoufox not installed"}
        if not options.video_path or not os.path.isfile(options.video_path):
            return {"success": False, "error": f"Video not found: {options.video_path}"}

        import threading, asyncio

        result_holder: Dict = {}

        def _run():
            # Force a clean asyncio event loop in this thread
            asyncio.set_event_loop(asyncio.new_event_loop())
            result_holder.update(self._do_upload(options))

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=900)  # 15 min max
        return result_holder if result_holder else {"success": False, "error": "Upload timed out"}

    # ── internal browser automation ──────────────────────────────────
    #
    # VERIFIED DOM structure from real YouTube Studio scraping (2025-02):
    #
    # Navigation:
    #   https://www.youtube.com/upload → redirects to Studio with upload dialog auto-open
    #   Upload dialog has input[type="file"] immediately available
    #
    # Upload progress:
    #   [class*="progress"] / [class*="upload"] elements show:
    #     "Video uploading" + "X% uploaded" → "Video upload complete"
    #   Text appears in multiple elements matching those selectors
    #
    # Wizard tabs (visible as buttons):
    #   "Details" | "Video elements" | "Checks" | "Visibility"
    #
    # Key elements:
    #   ytcp-button#next-button  → Next button (disabled attr = None when enabled)
    #   ytcp-button#done-button  → Done/Publish button on Visibility tab
    #   #title                   → Title field (auto-filled from filename)
    #   ytcp-button#reuse-details-button → Reuse details
    #   ytcp-button#toggle-button → Show more
    #
    # Privacy radio buttons:
    #   tp-yt-paper-radio-button[name="PUBLIC"]
    #   tp-yt-paper-radio-button[name="UNLISTED"]
    #   tp-yt-paper-radio-button[name="PRIVATE"]
    #
    # After Done: "Video published" dialog with link containing video ID
    #   a[href*="/video/XXXXXXXXXXX"] or a[href*="youtube.com/watch?v="]
    #

    @staticmethod
    def _dismiss_overlays(page):
        """Hide tp-yt-iron-overlay-backdrop that intercepts all pointer events."""
        try:
            page.evaluate("""
                document.querySelectorAll('tp-yt-iron-overlay-backdrop').forEach(el => {
                    el.style.display = 'none';
                    el.style.pointerEvents = 'none';
                    el.removeAttribute('opened');
                });
            """)
        except Exception:
            pass
        # Also try Escape to dismiss any popup dialog
        try:
            page.keyboard.press("Escape")
        except Exception:
            pass

    @staticmethod
    def _js_click(element):
        """Click an element via JavaScript to bypass overlay interception."""
        element.evaluate("el => el.click()")

    def _do_upload(self, options: YTUploadOptions) -> Dict:
        log = lambda msg: print(msg, flush=True)
        ctx = None

        try:
            camoufox = Camoufox(
                headless=False,
                geoip=True,
                persistent_context=True,
                user_data_dir=str(self.data_dir),
                locale="en-US",
                i_know_what_im_doing=True,
            )
            ctx = camoufox.start()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_viewport_size({"width": 1280, "height": 900})

            # ── Step 1: Go directly to upload URL ──
            # youtube.com/upload auto-redirects to Studio with upload dialog open
            log("📤 Navigating to YouTube upload page ...")
            page.goto("https://www.youtube.com/upload", wait_until="domcontentloaded", timeout=60_000)
            time.sleep(8)

            # ── Dismiss cookie consent / location popups ──
            for _ in range(3):
                try:
                    for sel in [
                        'button[aria-label*="Accept" i]',
                        'button[aria-label*="Agree" i]',
                        'button[aria-label*="consent" i]',
                        '[aria-label*="Accept all" i]',
                        'tp-yt-paper-dialog button.yt-spec-button-shape-next',
                        'button:has-text("Accept all")',
                        'button:has-text("I agree")',
                        'button:has-text("Accept")',
                        'button:has-text("Got it")',
                        'button:has-text("Dismiss")',
                        'button:has-text("OK")',
                        '#button[aria-label="Dismiss"]',
                    ]:
                        try:
                            btn = page.query_selector(sel)
                            if btn and btn.is_visible():
                                btn.click()
                                log(f"   ✓ Dismissed popup: {sel[:40]}")
                                time.sleep(2)
                        except Exception:
                            continue
                except Exception:
                    pass
                time.sleep(1)

            if "accounts.google.com" in page.url:
                log("❌ Not logged in — run:  python -m pipeline.youtube_uploader auth")
                ctx.close()
                return {"success": False, "error": "Not logged in"}

            # ── Collect existing video IDs to detect the NEW one later ──
            existing_ids = set()
            try:
                for link in page.query_selector_all('a[href*="/video/"]'):
                    href = link.get_attribute("href") or ""
                    m = re.search(r'/video/([a-zA-Z0-9_-]{11})', href)
                    if m:
                        existing_ids.add(m.group(1))
                log(f"   Found {len(existing_ids)} existing videos")
            except Exception:
                pass

            # ── Step 2: Find file input ──
            # The upload dialog should already be open with input[type="file"]
            log("📂 Looking for file input ...")
            file_input = None
            for attempt in range(30):
                file_input = page.query_selector('input[type="file"]')
                if file_input:
                    break
                # If landed on Studio dashboard without dialog, try Create menu
                if attempt == 10:
                    log("   File input not found yet — trying Create menu ...")
                    for sel in ['#create-icon', 'ytcp-button#create-icon', '[aria-label="Create"]']:
                        try:
                            btn = page.query_selector(sel)
                            if btn and btn.is_visible():
                                btn.click()
                                time.sleep(2)
                                break
                        except:
                            continue
                    # Click "Upload videos" from dropdown
                    for item in page.query_selector_all('tp-yt-paper-item, [role="menuitem"]'):
                        try:
                            if item.is_visible() and "upload" in (item.inner_text() or "").lower():
                                item.click()
                                time.sleep(3)
                                break
                        except:
                            continue
                time.sleep(1)

            if not file_input:
                ctx.close()
                return {"success": False, "error": "File input not found after 30s"}

            # ── Step 3: Set file ──
            log(f"📁 Uploading: {options.video_path}")
            file_input.set_input_files(options.video_path)
            time.sleep(5)

            # ── Step 4: Set title ──
            log("📝 Setting title ...")
            title_set = False
            for sel in [
                '#textbox[aria-label*="title" i]',
                'ytcp-social-suggestions-textbox #textbox',
                '#title-textarea #textbox',
                '#title #textbox',
                '#textbox',
            ]:
                try:
                    ti = page.query_selector(sel)
                    if ti and ti.is_visible():
                        ti.click()
                        time.sleep(0.3)
                        page.keyboard.press("Control+a")
                        time.sleep(0.2)
                        ti.fill(options.title)
                        title_set = True
                        log(f"   ✓ Title: {options.title[:60]}")
                        break
                except Exception:
                    continue
            if not title_set:
                log("   ⚠️ Could not set title — will use auto-generated from filename")

            # ── Step 5: Set description ──
            if options.description:
                log("📝 Setting description ...")
                for sel in [
                    '#description-textarea #textbox',
                    'div[aria-label*="description" i]',
                ]:
                    try:
                        di = page.query_selector(sel)
                        if di and di.is_visible():
                            di.click()
                            time.sleep(0.3)
                            di.fill(options.description)
                            log("   ✓ Description set")
                            break
                    except Exception:
                        continue

            # ── Step 5b: Set custom thumbnail ──
            if options.thumbnail_path and os.path.isfile(options.thumbnail_path):
                log("🖼️  Setting custom thumbnail ...")
                thumbnail_set = False
                try:
                    # YouTube Studio has a file input for thumbnail upload
                    # Look for the thumbnail upload input (input[type="file"] that accepts images)
                    thumb_inputs = page.query_selector_all('input[type="file"][accept*="image"], input[type="file"][accept*=".jpg"], input[type="file"][accept*=".jpeg"]')
                    for ti in thumb_inputs:
                        try:
                            ti.set_input_files(options.thumbnail_path)
                            thumbnail_set = True
                            log(f"   ✓ Thumbnail set: {os.path.basename(options.thumbnail_path)}")
                            time.sleep(3)
                            break
                        except Exception:
                            continue

                    # Fallback: click "Upload thumbnail" button then set file
                    if not thumbnail_set:
                        for sel in [
                            '#still-picker button',
                            'button[aria-label*="thumbnail" i]',
                            '#thumbnail-upload-button',
                            'ytcp-button[aria-label*="thumbnail" i]',
                        ]:
                            try:
                                btn = page.query_selector(sel)
                                if btn and btn.is_visible():
                                    btn.click()
                                    time.sleep(2)
                                    # Now look for the file input again
                                    fi = page.query_selector('input[type="file"][accept*="image"]')
                                    if fi:
                                        fi.set_input_files(options.thumbnail_path)
                                        thumbnail_set = True
                                        log(f"   ✓ Thumbnail set (via button): {os.path.basename(options.thumbnail_path)}")
                                        time.sleep(3)
                                        break
                            except Exception:
                                continue

                except Exception as e:
                    log(f"   ⚠️ Thumbnail upload failed: {e}")

                if not thumbnail_set:
                    log("   ⚠️ Could not set thumbnail — YouTube will auto-generate one")

            # ── Step 6: Wait for upload to complete ──
            # VERIFIED: progress elements with [class*="progress"] or [class*="upload"]
            # show text "Video uploading" + "X% uploaded" during upload,
            # then "Video upload complete" when done.
            log("⏳ Waiting for file upload to complete ...")
            upload_finished = False
            last_progress = ""
            for i in range(360):  # up to 12 minutes (2s intervals)
                try:
                    # PRIMARY CHECK: Look for progress text in progress/upload elements
                    progress_text = ""
                    for sel in ['[class*="progress"]', '[class*="upload"]']:
                        for el in page.query_selector_all(sel):
                            try:
                                txt = (el.inner_text() or "").strip()
                                if txt and ("upload" in txt.lower() or "%" in txt):
                                    progress_text = txt
                                    break
                            except:
                                pass
                        if progress_text:
                            break

                    if progress_text and progress_text != last_progress:
                        last_progress = progress_text
                        log(f"   📊 {progress_text}")

                    # Check if upload is complete
                    if "upload complete" in progress_text.lower():
                        upload_finished = True
                        log(f"   ✓ Upload complete! ({i * 2}s)")
                        break

                    # SECONDARY CHECK: body text scan for completion keywords
                    try:
                        body = (page.inner_text("body") or "").lower()
                        if "video upload complete" in body:
                            upload_finished = True
                            log(f"   ✓ Upload complete (body text) ({i * 2}s)")
                            break
                    except:
                        pass

                except Exception:
                    pass

                if i % 15 == 0 and i > 0:
                    log(f"   ... uploading ({i * 2}s)")
                time.sleep(2)

            if not upload_finished:
                log("   ⚠️ Upload progress unclear after 12 min — continuing anyway")

            time.sleep(2)

            # ── Step 6b: Select "No, it's not made for kids" ──
            # YouTube REQUIRES this before Next becomes enabled on Details page
            log("👶 Setting 'Not made for kids' ...")
            kids_set = False
            for attempt in range(15):
                try:
                    # Dismiss overlay before clicking
                    self._dismiss_overlays(page)

                    # Method 1: Radio button with name=VIDEO_MADE_FOR_KIDS_NOT_MFK
                    for sel in [
                        'tp-yt-paper-radio-button[name="VIDEO_MADE_FOR_KIDS_NOT_MFK"]',
                        '#not-made-for-kids-radio',
                        'tp-yt-paper-radio-button[name="NOT_MADE_FOR_KIDS"]',
                        '#radioLabel:has-text("No, it\'s not made for kids")',
                    ]:
                        try:
                            radio = page.query_selector(sel)
                            if radio and radio.is_visible():
                                self._js_click(radio)
                                kids_set = True
                                log("   ✓ Set: Not made for kids")
                                break
                        except Exception:
                            continue
                    if kids_set:
                        break

                    # Method 2: Find by text content
                    if not kids_set:
                        for el in page.query_selector_all('tp-yt-paper-radio-button, [role="radio"]'):
                            try:
                                txt = (el.inner_text() or "").lower()
                                if "not made for kids" in txt:
                                    self._js_click(el)
                                    kids_set = True
                                    log("   ✓ Set: Not made for kids (text match)")
                                    break
                            except Exception:
                                continue
                    if kids_set:
                        break
                except Exception:
                    pass
                time.sleep(1)
            if not kids_set:
                log("   ⚠️ Could not find 'Not made for kids' — Next may be blocked")

            time.sleep(2)

            # ── Step 7: Click Next 3 times (Details → Video elements → Checks → Visibility) ──
            log("📋 Completing upload wizard ...")
            for step_num, step_name in enumerate(["Video elements", "Checks", "Visibility"], 1):
                clicked = False
                for attempt in range(30):
                    try:
                        # Dismiss any popup that might be blocking
                        for popup_sel in [
                            'button:has-text("Got it")',
                            'button:has-text("Dismiss")',
                            'button:has-text("OK")',
                            'button:has-text("Not now")',
                            '#dismiss-button',
                        ]:
                            try:
                                pbtn = page.query_selector(popup_sel)
                                if pbtn and pbtn.is_visible():
                                    pbtn.click()
                                    time.sleep(1)
                            except Exception:
                                continue

                        # Dismiss overlay backdrop that blocks pointer events
                        self._dismiss_overlays(page)

                        # VERIFIED: ytcp-button#next-button, disabled=None when enabled
                        next_btn = page.query_selector('#next-button')
                        if next_btn and next_btn.is_visible():
                            disabled = next_btn.get_attribute("disabled")
                            if disabled is None:  # None means NOT disabled = enabled
                                self._js_click(next_btn)
                                clicked = True
                                log(f"   ✓ Next → {step_name}")
                                time.sleep(3)
                                break
                            elif attempt >= 10:
                                # Force JS click even if disabled, sometimes attr is stale
                                try:
                                    self._js_click(next_btn)
                                    clicked = True
                                    log(f"   ✓ Next → {step_name} (JS forced)")
                                    time.sleep(3)
                                    break
                                except Exception:
                                    pass
                    except Exception:
                        pass
                    time.sleep(1)
                if not clicked:
                    log(f"   ⚠️ Could not click Next for step {step_num} ({step_name})")

            # ── Step 8: Set privacy on Visibility tab ──
            log(f"🔒 Setting privacy: {options.privacy} ...")
            time.sleep(3)
            self._dismiss_overlays(page)
            privacy_set = False
            # Try multiple selector patterns for the privacy radio
            for val in [options.privacy.upper(), options.privacy.lower(), options.privacy.capitalize()]:
                for sel in [
                    f'tp-yt-paper-radio-button[name="{val}"]',
                    f'[name="{val}"]',
                    f'#privacy-radios tp-yt-paper-radio-button[name="{val}"]',
                ]:
                    try:
                        radio = page.query_selector(sel)
                        if radio and radio.is_visible():
                            self._js_click(radio)
                            privacy_set = True
                            log(f"   ✓ Privacy → {options.privacy}")
                            break
                    except Exception:
                        continue
                if privacy_set:
                    break

            # Fallback: try finding by text
            if not privacy_set:
                try:
                    for el in page.query_selector_all('tp-yt-paper-radio-button, [role="radio"]'):
                        txt = (el.inner_text() or "").strip().lower()
                        if options.privacy.lower() in txt:
                            self._js_click(el)
                            privacy_set = True
                            log(f"   ✓ Privacy → {options.privacy} (text match)")
                            break
                except Exception:
                    pass

            if not privacy_set:
                log("   ⚠️ Could not set privacy — will use default")

            time.sleep(2)

            # ── Step 9: Click Done / Save / Publish ──
            # VERIFIED: Done button text is "Save" (not "Done" or "Publish")
            log("🚀 Publishing (Save) ...")
            published = False
            for attempt in range(30):
                try:
                    self._dismiss_overlays(page)

                    # Dismiss any popup first
                    for popup_sel in [
                        'button:has-text("Got it")',
                        'button:has-text("Not now")',
                        'button:has-text("OK")',
                    ]:
                        try:
                            pbtn = page.query_selector(popup_sel)
                            if pbtn and pbtn.is_visible():
                                self._js_click(pbtn)
                                time.sleep(1)
                        except Exception:
                            continue

                    done_btn = page.query_selector('#done-button')
                    if done_btn:
                        disabled = done_btn.get_attribute("disabled")
                        btn_text = (done_btn.inner_text() or "").strip()
                        log(f"   Save/Done button: disabled={disabled} text={repr(btn_text)}")
                        if disabled is None:
                            self._js_click(done_btn)
                            published = True
                            log(f"   ✓ {btn_text or 'Save'} clicked!")
                            time.sleep(5)
                            break
                        elif attempt >= 10:
                            self._js_click(done_btn)
                            published = True
                            log(f"   ✓ {btn_text or 'Save'} clicked (JS forced)!")
                            time.sleep(5)
                            break
                except Exception:
                    pass
                time.sleep(1)

            if not published:
                log("   ⚠️ Could not click Save/Done — trying fallback selectors")
                self._dismiss_overlays(page)
                for sel in ['#done-button', '#publish-button', 'ytcp-button#done-button']:
                    try:
                        btn = page.query_selector(sel)
                        if btn:
                            self._js_click(btn)
                            published = True
                            log("   ✓ Save/Publish clicked (fallback JS)")
                            time.sleep(5)
                            break
                    except Exception:
                        continue

            # ── Step 10: Wait for success & find video ID ──
            log("⏳ Waiting for publish confirmation ...")
            video_id = None
            for i in range(90):  # up to ~4.5 minutes
                try:
                    # Method 1: Look for video links that are NEW
                    for link in page.query_selector_all('a[href*="youtube.com/watch"], a[href*="/video/"], a[href*="youtu.be"]'):
                        href = link.get_attribute("href") or ""
                        m = re.search(r'(?:watch\?v=|/video/|youtu\.be/)([a-zA-Z0-9_-]{11})', href)
                        if m and m.group(1) not in existing_ids:
                            video_id = m.group(1)
                            break

                    # Method 2: Check URL bar
                    if not video_id:
                        m = re.search(r'/video/([a-zA-Z0-9_-]{11})', page.url)
                        if m and m.group(1) not in existing_ids:
                            video_id = m.group(1)

                    # Method 3: Check for "Video published" text → then scan all links
                    if not video_id:
                        try:
                            body = (page.inner_text("body") or "").lower()
                            if "video published" in body or "video link" in body:
                                for el in page.query_selector_all('a'):
                                    href = el.get_attribute("href") or ""
                                    m = re.search(r'(?:watch\?v=|/video/|youtu\.be/)([a-zA-Z0-9_-]{11})', href)
                                    if m and m.group(1) not in existing_ids:
                                        video_id = m.group(1)
                                        break
                        except Exception:
                            pass

                except Exception:
                    pass

                if video_id:
                    break

                if i % 10 == 0 and i > 0:
                    log(f"   ... waiting for video ID ({i * 3}s)")
                time.sleep(3)

            try:
                ctx.close()
            except Exception:
                pass

            if video_id:
                url = f"https://youtube.com/watch?v={video_id}"
                log(f"\n🎉 Uploaded!  {url}")
                return {"success": True, "video_id": video_id, "url": url}
            else:
                log("⚠️ Upload likely done but video ID not found — check Studio manually")
                return {"success": True, "video_id": None, "url": None, "note": "check manually"}

        except Exception as e:
            logger.exception("YouTube upload error")
            try:
                ctx.close()
            except Exception:
                pass
            return {"success": False, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────
# High-level manager (same API as CPA-Video YouTubeManager)
# ─────────────────────────────────────────────────────────────────────

class YouTubeManager:
    """Manage authentication and uploads for one or more YT channels."""

    def __init__(self):
        self.channels: Dict[str, YouTubeUploader] = {}

    def list_channels(self) -> List[str]:
        return sorted(p.stem for p in CREDENTIALS_DIR.glob("*.json"))

    def ensure_authenticated(self, channel: str) -> bool:
        auth = YouTubeAuthenticator(channel)
        if auth.is_authenticated():
            return True
        return auth.authenticate()

    def upload_video(
        self,
        channel: str,
        video_path: str,
        title: str,
        description: str = "",
        privacy: str = "PUBLIC",
        tags: Optional[List[str]] = None,
        thumbnail_path: Optional[str] = None,
    ) -> Dict:
        if not self.ensure_authenticated(channel):
            return {"success": False, "error": f"Channel '{channel}' not authenticated"}

        uploader = YouTubeUploader(channel)
        opts = YTUploadOptions(
            title=title,
            description=description,
            privacy=privacy,
            tags=tags,
            video_path=video_path,
            thumbnail_path=thumbnail_path,
        )
        return uploader.upload(opts)


# ─────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage:")
        print("  python -m pipeline.youtube_uploader auth [channel]")
        print("  python -m pipeline.youtube_uploader list")
        print('  python -m pipeline.youtube_uploader upload <video> <title> [channel]')
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "auth":
        name = sys.argv[2] if len(sys.argv) > 2 else "default"
        YouTubeAuthenticator(name).authenticate()
    elif cmd == "list":
        mgr = YouTubeManager()
        channels = mgr.list_channels()
        print(f"Authenticated channels: {channels or '(none)'}")
    elif cmd == "upload":
        vpath = sys.argv[2]
        title = sys.argv[3]
        ch = sys.argv[4] if len(sys.argv) > 4 else "default"
        result = YouTubeManager().upload_video(ch, vpath, title)
        print(result)
