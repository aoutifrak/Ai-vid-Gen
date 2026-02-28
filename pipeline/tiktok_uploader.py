"""
tiktok_uploader.py — Browser-based TikTok upload via Camoufox.

Adapted from CPA-Video's tiktok_video_uploader.py.
Uses Camoufox with persistent login to upload videos without needing
access to the tiktok-uploader library or TikTok API credentials.

Authentication:
    1. First run:  opens browser → user logs in → cookies saved
    2. Subsequent: reuses saved browser profile

Usage:
    python -m pipeline.tiktok_uploader auth [account]
    python -m pipeline.tiktok_uploader upload <video> <description> [account]
"""

import os
import json
import time
import logging
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional, Dict, List

from pipeline.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# Browser availability
HAS_CAMOUFOX = False
try:
    from camoufox.sync_api import Camoufox
    HAS_CAMOUFOX = True
except ImportError:
    pass

# Paths
CREDENTIALS_DIR = PROJECT_ROOT / "credentials" / "tiktok"
CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
CAMOUFOX_DATA_DIR = PROJECT_ROOT / "credentials" / "camoufox_data"
CAMOUFOX_DATA_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class TTUploadOptions:
    """Options for a TikTok upload."""
    description: str
    video_path: Optional[str] = None
    hashtags: List[str] = field(default_factory=list)
    comment: bool = True
    duet: bool = True
    stitch: bool = True


# ─────────────────────────────────────────────────────────────────────
# Authenticator
# ─────────────────────────────────────────────────────────────────────

class TikTokAuthenticator:
    """Open Camoufox browser for TikTok login."""

    def __init__(self, account_name: str = "default"):
        self.account_name = account_name
        self.data_dir = CAMOUFOX_DATA_DIR / "tiktok" / account_name
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.marker = CREDENTIALS_DIR / f"{account_name}.json"

    def is_authenticated(self) -> bool:
        return self.marker.exists()

    def authenticate(self) -> bool:
        """Open browser for TikTok login (runs in separate thread to avoid asyncio conflicts)."""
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
                logger.error("TikTok auth thread error: %s", e)

        thread = threading.Thread(target=_run_auth)
        thread.start()
        thread.join(timeout=600)  # 10 min max for user to log in
        return result_holder["success"]

    def _do_authenticate(self) -> bool:
        """Internal: open browser for login (must run in clean thread)."""
        print("\n🦊 Opening browser for TikTok login ...")
        print("   1) Log in to your TikTok account")
        print("   2) Navigate to https://www.tiktok.com/creator-center/upload")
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
            page.goto("https://www.tiktok.com/creator-center/upload", wait_until="domcontentloaded", timeout=60_000)

            try:
                page.wait_for_event("close", timeout=300_000)
            except Exception:
                pass

            try:
                ctx.close()
            except Exception:
                pass

            self.marker.write_text(json.dumps({
                "account": self.account_name,
                "data_dir": str(self.data_dir),
                "authenticated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, indent=2))
            print("✅ TikTok authentication saved.")
            return True

        except Exception as e:
            logger.error("TikTok auth failed: %s", e)
            return False


# ─────────────────────────────────────────────────────────────────────
# Uploader
# ─────────────────────────────────────────────────────────────────────

class TikTokUploader:
    """Upload a video to TikTok via browser automation."""

    def __init__(self, account_name: str = "default"):
        self.account_name = account_name
        self.data_dir = CAMOUFOX_DATA_DIR / "tiktok" / account_name

    def upload(self, options: TTUploadOptions) -> Dict:
        """Upload video to TikTok. Returns {success, error}."""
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
        thread.join(timeout=600)  # 10 min max
        return result_holder if result_holder else {"success": False, "error": "Upload timed out"}

    # ── internal ───────────────────────────────────────────────────
    #
    # VERIFIED DOM structure from real TikTok Studio scraping (2025-02):
    #
    # Navigation:
    #   https://www.tiktok.com/tiktokstudio/upload (redirected from creator-center/upload)
    #   Upload page has input[type="file"] immediately available
    #
    # Upload progress (elements matching [class*="upload"]):
    #   During upload: "75.97%", "16.99MB/17.84MB\nDuration: 1m31s"
    #   When complete: "Uploaded（17.84MB）" or "Uploaded (17.84MB)"
    #   File info: "compilation_0007.mp4\n1080P"
    #
    # Page buttons (standard <button> elements):
    #   "Upload", "Home", "Posts", "Analytics", "Comments", "Inspiration", "Creator Academy"
    #   NOTE: The "Post" button is NOT a standard <button>, it's a <div> with click handler
    #
    # Caption/description:
    #   contenteditable div or similar editor element
    #
    # Post button: likely a <div> element — search for text "Post" in visible divs
    #   Also check for [data-e2e] attributes and [class*="post"] / [class*="Post"]
    #

    def _do_upload(self, options: TTUploadOptions) -> Dict:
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

            # ── Step 1: Navigate to TikTok Studio upload ──
            log("📤 Navigating to TikTok Studio upload ...")
            page.goto("https://www.tiktok.com/tiktokstudio/upload", wait_until="domcontentloaded", timeout=60_000)
            time.sleep(10)

            # Check if redirected to login
            if "login" in page.url.lower():
                log("❌ Not logged in — run: python -m pipeline.tiktok_uploader auth")
                ctx.close()
                return {"success": False, "error": "Not logged in"}

            # ── Step 2: Find file input ──
            log("📂 Looking for file input ...")
            file_input = None
            for attempt in range(30):
                file_input = page.query_selector('input[type="file"]')
                if file_input:
                    break
                # Try revealing hidden inputs
                try:
                    page.evaluate("""
                        document.querySelectorAll('input[type="file"]').forEach(el => {
                            el.style.display = 'block';
                            el.style.opacity = '1';
                            el.style.position = 'relative';
                        });
                    """)
                    file_input = page.query_selector('input[type="file"]')
                    if file_input:
                        break
                except Exception:
                    pass
                time.sleep(1)

            if not file_input:
                ctx.close()
                return {"success": False, "error": "File input not found on TikTok upload page"}

            # ── Step 3: Set file ──
            log(f"📁 Uploading: {options.video_path}")
            file_input.set_input_files(options.video_path)
            time.sleep(8)

            # ── Step 4: Wait for upload to complete ──
            # VERIFIED: progress elements with [class*="upload"] show:
            #   During upload: percentage like "75.97%", file size like "16.99MB/17.84MB"
            #   When complete: "Uploaded（17.84MB）" or "Uploaded (17.84MB)"
            log("⏳ Waiting for file upload to complete ...")
            upload_done = False
            last_progress = ""
            for i in range(300):  # up to 5 minutes
                try:
                    # PRIMARY CHECK: Look for "Uploaded" text in progress/upload elements
                    for sel in ['[class*="upload"]', '[class*="progress"]', '[class*="status"]']:
                        for el in page.query_selector_all(sel):
                            try:
                                txt = (el.inner_text() or "").strip()
                                if not txt:
                                    continue
                                low = txt.lower()

                                # Upload complete indicator
                                if "uploaded" in low and ("mb" in low or "gb" in low or "kb" in low):
                                    upload_done = True
                                    log(f"   ✓ Upload complete: {txt[:60]}")
                                    break

                                # Show progress updates
                                if ("%" in txt or "mb/" in low) and txt != last_progress:
                                    last_progress = txt
                                    log(f"   📊 {txt[:60]}")
                            except:
                                pass
                        if upload_done:
                            break

                    if upload_done:
                        break

                    # SECONDARY CHECK: body text scan
                    try:
                        body = (page.inner_text("body") or "").lower()
                        if "uploaded" in body and ("mb" in body or "gb" in body):
                            # More specific check - look for "Uploaded（" pattern
                            import re
                            if re.search(r'uploaded[（(]\s*\d+', body):
                                upload_done = True
                                log("   ✓ Upload complete (body text)")
                                break
                    except:
                        pass

                except Exception:
                    pass

                if i % 30 == 0 and i > 0:
                    log(f"   ... uploading ({i}s)")
                time.sleep(1)

            if not upload_done:
                log("   ⚠️ Upload may not be complete after 5 min — continuing")

            time.sleep(3)

            # ── Step 5: Set description / caption + hashtags ──
            full_desc = options.description
            if options.hashtags:
                hashtags_str = " ".join(f"#{h.lstrip('#')}" for h in options.hashtags)
                full_desc = f"{full_desc} {hashtags_str}"

            log("📝 Setting description ...")
            desc_set = False
            for selector in [
                'div[contenteditable="true"][data-placeholder*="caption" i]',
                'div[contenteditable="true"][data-placeholder*="describe" i]',
                'div[contenteditable="true"][class*="caption"]',
                'div[contenteditable="true"][class*="editor"]',
                'div[contenteditable="true"]',
                'textarea[placeholder*="caption" i]',
                'textarea[placeholder*="description" i]',
                'textarea',
            ]:
                try:
                    desc_input = page.query_selector(selector)
                    if desc_input and desc_input.is_visible():
                        desc_input.click()
                        time.sleep(0.5)
                        page.keyboard.press("Control+a")
                        time.sleep(0.2)
                        page.keyboard.type(full_desc, delay=20)
                        desc_set = True
                        log(f"   ✓ Description set ({len(full_desc)} chars)")
                        break
                except Exception:
                    continue

            if not desc_set:
                log("   ⚠️ Could not set description — posting without caption")

            time.sleep(2)

            # ── Step 6: Click the Post button ──
            # TikTok requires TWO clicks:
            #   1st click: "Post" button on the upload form
            #   2nd click: "Post now" button on the confirmation dialog

            def _find_and_click_button(target_texts, attempt_label=""):
                """Find and click a button matching one of target_texts. Returns True if clicked."""
                target_texts_lower = [t.lower() for t in target_texts]

                # Strategy 1: data-e2e attribute (most reliable for TikTok)
                for sel in [
                    '[data-e2e*="post"]',
                    '[class*="post-btn"]',
                    '[class*="PostBtn"]',
                    '[class*="post_btn"]',
                ]:
                    try:
                        for btn in page.query_selector_all(sel):
                            if btn and btn.is_visible():
                                txt = (btn.inner_text() or "").strip()
                                if txt.lower() in target_texts_lower:
                                    btn.click()
                                    log(f"   ✓ Clicked{attempt_label} (selector: {sel}, text: '{txt}')")
                                    return True
                    except Exception:
                        continue

                # Strategy 2: Scan all clickable elements by text
                try:
                    clicked = page.evaluate("""
                        (targets) => {
                            const els = document.querySelectorAll('button, div[role="button"], [class*="post"], [class*="Post"], [class*="btn"], [class*="confirm"]');
                            for (const el of els) {
                                const txt = (el.textContent || '').trim().toLowerCase();
                                if (targets.includes(txt) && el.offsetParent !== null) {
                                    el.click();
                                    return txt;
                                }
                            }
                            return null;
                        }
                    """, target_texts_lower)
                    if clicked:
                        log(f"   ✓ Clicked via JS{attempt_label} (text: '{clicked}')")
                        return True
                except Exception:
                    pass

                return False

            # --- 1st click: "Post" ---
            log("🚀 Clicking Post ...")
            post_clicked = False
            for retry in range(10):
                if _find_and_click_button(["Post", "Post video"], " [Post]"):
                    post_clicked = True
                    break
                time.sleep(1)

            if not post_clicked:
                log("   ❌ Could not find Post button")
                ctx.close()
                return {"success": False, "error": "Post button not found"}

            # Wait for confirmation dialog to appear
            time.sleep(5)

            # --- 2nd click: "Post now" ---
            log("🚀 Clicking 'Post now' (confirmation) ...")
            postnow_clicked = False
            for retry in range(15):
                if _find_and_click_button(["Post now", "Post Now", "Confirm", "post now"], " [Post now]"):
                    postnow_clicked = True
                    break
                time.sleep(1)

            if not postnow_clicked:
                log("   ⚠️ 'Post now' button not found — may already be submitting")

            # ── Step 7: Wait for post confirmation ──
            log("⏳ Waiting for post confirmation ...")
            confirmed = False

            for i in range(90):  # up to 90 seconds
                try:
                    current_url = page.url.lower()
                    page_text = (page.inner_text("body") or "").lower()

                    # Check for success/processing text indicators
                    if any(phrase in page_text for phrase in [
                        "your video is being uploaded",
                        "video uploaded",
                        "has been uploaded",
                        "successfully posted",
                        "manage your posts",
                        "upload another",
                        "your video is now live",
                        "your video is being processed",
                        "upload more",
                        "go to manage",
                        "your video has been published",
                        "was posted",
                        "post submitted",
                        "posting video",
                        "processing will continue",
                        "leaving this page",
                        "are you sure",
                    ]):
                        confirmed = True
                        log("   ✓ Confirmation text detected")
                        break

                    # Check if URL changed to manage/content/profile page
                    if any(path in current_url for path in [
                        "/manage", "/content", "/profile", "success",
                    ]):
                        confirmed = True
                        log("   ✓ Redirected to post-publish page")
                        break

                    # Check if the Post / Post now buttons disappeared (form submitted)
                    if i > 5:
                        post_btn_gone = True
                        for sel in ['[data-e2e*="post"]']:
                            try:
                                btn = page.query_selector(sel)
                                if btn and btn.is_visible():
                                    txt = (btn.inner_text() or "").strip().lower()
                                    if txt in ("post", "post now", "post video"):
                                        post_btn_gone = False
                            except:
                                pass
                        if post_btn_gone:
                            confirmed = True
                            log("   ✓ Post button disappeared (video submitted)")
                            break

                    # Check if page returned to fresh upload state
                    if i > 10:
                        fi = page.query_selector('input[type="file"]')
                        if fi and fi.is_visible():
                            confirmed = True
                            log("   ✓ Upload page reset (video was posted)")
                            break

                except Exception:
                    pass

                if i % 15 == 0 and i > 0:
                    log(f"   ... waiting ({i}s)")
                time.sleep(1)

            time.sleep(3)

            try:
                ctx.close()
            except Exception:
                pass

            if confirmed:
                log("✅ TikTok upload confirmed!")
                return {"success": True}
            else:
                # Both clicks were attempted — video very likely posted
                log("⚠️ Post clicked but confirmation not detected — video likely posted")
                return {"success": True, "note": "confirmation unclear, check manually"}

        except Exception as e:
            logger.exception("TikTok upload error")
            try:
                if ctx:
                    ctx.close()
            except Exception:
                pass
            return {"success": False, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────
# Manager
# ─────────────────────────────────────────────────────────────────────

class TikTokManager:
    """Manage TikTok account authentication and uploads."""

    def __init__(self):
        self.accounts: Dict[str, TikTokUploader] = {}

    def list_accounts(self) -> List[str]:
        return sorted(p.stem for p in CREDENTIALS_DIR.glob("*.json"))

    def ensure_authenticated(self, account: str) -> bool:
        auth = TikTokAuthenticator(account)
        if auth.is_authenticated():
            return True
        return auth.authenticate()

    def upload_video(
        self,
        account: str,
        video_path: str,
        description: str,
        hashtags: Optional[List[str]] = None,
    ) -> Dict:
        if not self.ensure_authenticated(account):
            return {"success": False, "error": f"Account '{account}' not authenticated"}

        uploader = TikTokUploader(account)
        opts = TTUploadOptions(
            description=description,
            hashtags=hashtags or [],
            video_path=video_path,
        )
        return uploader.upload(opts)


# ─────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage:")
        print("  python -m pipeline.tiktok_uploader auth [account]")
        print("  python -m pipeline.tiktok_uploader list")
        print('  python -m pipeline.tiktok_uploader upload <video> <description> [account]')
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "auth":
        name = sys.argv[2] if len(sys.argv) > 2 else "default"
        TikTokAuthenticator(name).authenticate()
    elif cmd == "list":
        mgr = TikTokManager()
        accounts = mgr.list_accounts()
        print(f"Authenticated accounts: {accounts or '(none)'}")
    elif cmd == "upload":
        vpath = sys.argv[2]
        desc = sys.argv[3]
        acc = sys.argv[4] if len(sys.argv) > 4 else "default"
        result = TikTokManager().upload_video(acc, vpath, desc)
        print(result)
