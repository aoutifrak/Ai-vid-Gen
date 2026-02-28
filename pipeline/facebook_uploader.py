"""
facebook_uploader.py — Browser-based Facebook Page video upload via Camoufox.

Uses Camoufox (anti-detect browser) with persistent login session
to upload videos to a Facebook Page without needing Graph API keys.

Authentication flow:
    1. First run:  opens browser → user logs into Facebook → cookies saved
    2. Subsequent: reuses saved browser profile (no re-login needed)

VERIFIED DOM structure from real Facebook scraping (2026-02):

Navigation:
  https://web.facebook.com/ (home feed, logged in)

Upload flow (Photo/video → desc → Next → title/tags → Next → Post):
  1. Click "Photo/video" button on feed
  2. File input: input[type="file"] with accept containing "video/*"
  3. Description: div[role="textbox"][contenteditable="true"]
  4. Click "Next" (1st): goes to title/tags/captions screen
  5. Set title ("Reel title") + tags
  6. Click "Next" (2nd): goes to final review screen
     (Post audience, Tag/collaborate, Scheduling, Share to groups, Boost)
  7. Click "Post": button text='Post' aria='Post'
  8. After posting: redirects to facebook.com/reel/{reel_id} or back to feed
     Body text may contain: "Your post has successfully been shared"

Usage:
    python -m pipeline.facebook_uploader auth [page_name]
    python -m pipeline.facebook_uploader list
    python -m pipeline.facebook_uploader upload <video> <description> [page_name]
"""

import os
import re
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
CREDENTIALS_DIR = PROJECT_ROOT / "credentials" / "facebook"
CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
CAMOUFOX_DATA_DIR = PROJECT_ROOT / "credentials" / "camoufox_data"
CAMOUFOX_DATA_DIR.mkdir(parents=True, exist_ok=True)


@dataclass
class FBUploadOptions:
    """Options for a Facebook Page video upload."""
    description: str
    title: str = ""
    video_path: Optional[str] = None
    hashtags: List[str] = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────
# Authenticator
# ─────────────────────────────────────────────────────────────────────

class FacebookAuthenticator:
    """Open Camoufox browser for Facebook login."""

    def __init__(self, page_name: str = "default"):
        self.page_name = page_name
        self.data_dir = CAMOUFOX_DATA_DIR / "facebook" / page_name
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.marker = CREDENTIALS_DIR / f"{page_name}.json"

    def is_authenticated(self) -> bool:
        return self.marker.exists()

    def authenticate(self) -> bool:
        """Open browser for Facebook login (runs in separate thread)."""
        if not HAS_CAMOUFOX:
            logger.error("Camoufox not installed.  pip install camoufox[geoip] && camoufox fetch")
            return False

        import threading, asyncio

        result_holder = {"success": False}

        def _run_auth():
            asyncio.set_event_loop(asyncio.new_event_loop())
            try:
                result_holder["success"] = self._do_authenticate()
            except Exception as e:
                logger.error("Facebook auth thread error: %s", e)

        thread = threading.Thread(target=_run_auth)
        thread.start()
        thread.join(timeout=600)
        return result_holder["success"]

    def _do_authenticate(self) -> bool:
        """Internal: open browser for login."""
        print("\n🦊 Opening browser for Facebook login ...")
        print("   1) Log in to your Facebook account")
        print("   2) Make sure you can access your Facebook Page")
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
            page.goto("https://www.facebook.com", wait_until="domcontentloaded", timeout=60_000)

            try:
                page.wait_for_event("close", timeout=300_000)
            except Exception:
                pass

            try:
                ctx.close()
            except Exception:
                pass

            self.marker.write_text(json.dumps({
                "page": self.page_name,
                "data_dir": str(self.data_dir),
                "authenticated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, indent=2))
            print("✅ Facebook authentication saved.")
            return True

        except Exception as e:
            logger.error("Facebook auth failed: %s", e)
            return False


# ─────────────────────────────────────────────────────────────────────
# Uploader
# ─────────────────────────────────────────────────────────────────────

class FacebookUploader:
    """Upload a Reel to Facebook via browser automation."""

    def __init__(self, page_name: str = "default"):
        self.page_name = page_name
        self.data_dir = CAMOUFOX_DATA_DIR / "facebook" / page_name

    def upload(self, options: FBUploadOptions) -> Dict:
        """Upload video as a Facebook Reel. Returns {success, reel_id, url, error}."""
        if not HAS_CAMOUFOX:
            return {"success": False, "error": "Camoufox not installed"}
        if not options.video_path or not os.path.isfile(options.video_path):
            return {"success": False, "error": f"Video not found: {options.video_path}"}

        import threading, asyncio

        result_holder: Dict = {}

        def _run():
            asyncio.set_event_loop(asyncio.new_event_loop())
            result_holder.update(self._do_upload(options))

        thread = threading.Thread(target=_run)
        thread.start()
        thread.join(timeout=600)  # 10 min max
        return result_holder if result_holder else {"success": False, "error": "Upload timed out"}

    def _do_upload(self, options: FBUploadOptions) -> Dict:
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

            # ── Step 1: Navigate to Facebook home ──
            log("📤 Navigating to Facebook ...")
            page.goto("https://www.facebook.com", wait_until="domcontentloaded", timeout=60_000)
            time.sleep(8)

            # Check if logged in
            if "login" in page.url.lower() and "facebook.com/login" in page.url.lower():
                log("❌ Not logged in — run: python -m pipeline.facebook_uploader auth")
                ctx.close()
                return {"success": False, "error": "Not logged in"}

            # ── Step 2: Click "Photo/video" button ──
            # VERIFIED: div[role="button"] with text "Photo/video" on the home feed
            log("📷 Clicking 'Photo/video' ...")
            pv_clicked = False
            for attempt in range(20):
                # Strategy 1: Scan role="button" elements for text match
                try:
                    clicked = page.evaluate("""
                        (() => {
                            const els = document.querySelectorAll('[role="button"]');
                            for (const el of els) {
                                const txt = (el.textContent || '').trim();
                                if (txt === 'Photo/video' && el.offsetParent !== null) {
                                    el.click();
                                    return true;
                                }
                            }
                            return false;
                        })()
                    """)
                    if clicked:
                        pv_clicked = True
                        log("   ✓ Photo/video button clicked")
                        break
                except Exception:
                    pass

                # Strategy 2: aria-label
                for sel in ['[aria-label="Photo/video"]', '[aria-label="Photo/Video"]']:
                    try:
                        btn = page.query_selector(sel)
                        if btn and btn.is_visible():
                            btn.click()
                            pv_clicked = True
                            log("   ✓ Photo/video button clicked (aria-label)")
                            break
                    except:
                        continue
                if pv_clicked:
                    break
                time.sleep(1)

            if not pv_clicked:
                ctx.close()
                return {"success": False, "error": "Could not find 'Photo/video' button on Facebook feed"}

            time.sleep(5)

            # ── Step 3: Find file input and set video ──
            # VERIFIED: input[type="file"] with accept containing "video/*"
            log("📂 Looking for file input ...")
            file_input = None
            for attempt in range(30):
                for fi in page.query_selector_all('input[type="file"]'):
                    try:
                        accept = fi.get_attribute("accept") or ""
                        if "video" in accept:
                            file_input = fi
                            break
                    except:
                        continue
                if file_input:
                    break

                # Try making hidden inputs visible
                if attempt % 10 == 5:
                    try:
                        page.evaluate("""
                            document.querySelectorAll('input[type="file"]').forEach(el => {
                                el.style.display = 'block';
                                el.style.opacity = '1';
                                el.style.position = 'relative';
                            });
                        """)
                    except:
                        pass
                time.sleep(1)

            if not file_input:
                ctx.close()
                return {"success": False, "error": "Video file input not found"}

            log(f"📁 Uploading: {options.video_path}")
            file_input.set_input_files(options.video_path)
            time.sleep(10)

            # ── Step 4: Set description + hashtags ──
            full_desc = options.description
            if options.hashtags:
                hashtags_str = " ".join(f"#{h.lstrip('#')}" for h in options.hashtags)
                full_desc = f"{full_desc} {hashtags_str}"

            log("📝 Setting description ...")
            desc_set = False

            # VERIFIED: div[role="textbox"][contenteditable="true"] with class "notranslate"
            for selector in [
                'div[role="textbox"][contenteditable="true"].notranslate',
                'div[role="textbox"][contenteditable="true"]',
                'div[contenteditable="true"][class*="notranslate"]',
                'div[contenteditable="true"]',
            ]:
                try:
                    desc_input = page.query_selector(selector)
                    if desc_input and desc_input.is_visible():
                        desc_input.click()
                        time.sleep(0.5)
                        page.keyboard.press("Control+a")
                        time.sleep(0.2)
                        page.keyboard.type(full_desc, delay=15)
                        desc_set = True
                        log(f"   ✓ Description set ({len(full_desc)} chars)")
                        break
                except Exception:
                    continue

            if not desc_set:
                log("   ⚠️ Could not set description — posting without caption")

            time.sleep(3)

            # ── Helper: click a button by text/aria-label INSIDE the reel form only ──
            def _click_button(target_texts, label="", timeout=30):
                """Find and click a visible on-screen button matching target text.
                
                VERIFIED from DOM captures:
                - The upload wizard content lives in form[aria-label*="Create reel"]
                  or the [role="dialog"] itself (for step 1 Next button)
                - Background feed has a "Share" button (216x32) and "Next items" (48x48)
                  that MUST be excluded
                - Off-screen old panels have buttons at negative x — skip those
                - Real Next/Post buttons are ~336px wide at positive x ~70
                """
                targets_lower = [t.lower() for t in target_texts]
                for attempt in range(timeout):
                    try:
                        clicked = page.evaluate("""
                            (targets) => {
                                // Strategy 1: Look inside the Create reel form (main content area)
                                const containers = document.querySelectorAll(
                                    'form[aria-label*="Create reel"], form[aria-label*="Create post"]'
                                );
                                for (const container of containers) {
                                    const els = container.querySelectorAll('[role="button"], button');
                                    for (const el of els) {
                                        const txt = (el.textContent || '').trim().toLowerCase();
                                        const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                                        if (!(targets.includes(txt) || targets.includes(lbl))) continue;
                                        const rect = el.getBoundingClientRect();
                                        // Must be on-screen (positive x) and reasonably sized (not an icon)
                                        if (rect.x < 0 || rect.width < 100) continue;
                                        el.click();
                                        return txt || lbl;
                                    }
                                }
                                
                                // Strategy 2: Look inside [role="dialog"] (covers step 1 Next)
                                const dialogs = document.querySelectorAll('[role="dialog"]');
                                for (const dialog of dialogs) {
                                    const els = dialog.querySelectorAll('[role="button"], button');
                                    for (const el of els) {
                                        const txt = (el.textContent || '').trim().toLowerCase();
                                        const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                                        if (!(targets.includes(txt) || targets.includes(lbl))) continue;
                                        const rect = el.getBoundingClientRect();
                                        if (rect.x < 0 || rect.width < 100) continue;
                                        el.click();
                                        return txt || lbl;
                                    }
                                }
                                
                                return null;
                            }
                        """, targets_lower)
                        if clicked:
                            log(f"   ✓ {label} clicked (text: '{clicked}')")
                            return True
                    except Exception:
                        pass

                    # Fallback: specific aria-label selectors scoped to form
                    for txt in target_texts:
                        for sel in [
                            f'form[aria-label*="Create reel"] [aria-label="{txt}"][role="button"]',
                            f'form[aria-label*="Create post"] [aria-label="{txt}"][role="button"]',
                            f'[role="dialog"] [aria-label="{txt}"][role="button"]',
                        ]:
                            try:
                                btn = page.query_selector(sel)
                                if btn and btn.is_visible():
                                    box = btn.bounding_box()
                                    if box and box["x"] >= 0 and box["width"] >= 100:
                                        btn.click()
                                        log(f"   ✓ {label} clicked (selector: {sel})")
                                        return True
                            except:
                                continue

                    if attempt % 10 == 0 and attempt > 0:
                        log(f"   ... waiting for {label} button ({attempt}s)")
                    time.sleep(1)
                return False

            # ── Step 5: Click "Next" (1st time) → goes to title/tags screen ──
            log("➡️ Clicking 'Next' (1st) ...")
            if not _click_button(["Next"], "Next", timeout=30):
                log("   ⚠️ 'Next' button not found — trying to continue")

            time.sleep(5)

            # ── Step 6: Set title and tags on the second screen ──
            # After first Next, Facebook shows a screen with title input and tag fields
            log("📝 Setting title ...")
            title_set = False
            if options.title:
                # Try various title input selectors
                for selector in [
                    'input[aria-label*="itle" i]',
                    'input[aria-label*="Title" i]',
                    'input[placeholder*="itle" i]',
                    'input[placeholder*="Title" i]',
                    'input[type="text"]',
                    'div[role="textbox"][contenteditable="true"]',
                ]:
                    try:
                        title_inputs = page.query_selector_all(selector)
                        for ti in title_inputs:
                            if ti and ti.is_visible():
                                ti.click()
                                time.sleep(0.3)
                                page.keyboard.press("Control+a")
                                time.sleep(0.2)
                                # Use fill for input elements, type for contenteditable
                                tag_name = ti.evaluate("el => el.tagName")
                                if tag_name == "INPUT":
                                    ti.fill(options.title)
                                else:
                                    page.keyboard.type(options.title, delay=15)
                                title_set = True
                                log(f"   ✓ Title set: {options.title[:60]}")
                                break
                    except Exception:
                        continue
                    if title_set:
                        break

            if not title_set and options.title:
                log("   ⚠️ Could not set title — continuing without")

            time.sleep(2)

            # Set tags if there's a tags input on this screen
            if options.hashtags:
                log("🏷️ Setting tags ...")
                tags_set = False
                tags_text = ", ".join(h.lstrip("#") for h in options.hashtags)
                for selector in [
                    'input[aria-label*="ag" i]',
                    'input[aria-label*="Tag" i]',
                    'input[placeholder*="ag" i]',
                    'input[placeholder*="Tag" i]',
                    'input[placeholder*="topic" i]',
                ]:
                    try:
                        tag_input = page.query_selector(selector)
                        if tag_input and tag_input.is_visible():
                            tag_input.click()
                            time.sleep(0.3)
                            # Type tags one by one with Enter between them
                            for tag in options.hashtags[:10]:
                                tag_clean = tag.lstrip("#")
                                page.keyboard.type(tag_clean, delay=15)
                                time.sleep(0.5)
                                page.keyboard.press("Enter")
                                time.sleep(0.3)
                            tags_set = True
                            log(f"   ✓ Tags set ({len(options.hashtags)} tags)")
                            break
                    except Exception:
                        continue

                if not tags_set:
                    log("   ⚠️ Could not find tags input — skipping")

            time.sleep(3)

            # ── Step 7: Click "Next" (2nd time) → goes to final review screen ──
            # VERIFIED from DOM capture: after title/tags, Next goes to review screen
            # with Post audience, Tag/collaborate, Scheduling, Share to groups, Boost post
            log("➡️ Clicking 'Next' (2nd) ...")
            if not _click_button(["Next"], "Next (2nd)", timeout=30):
                log("   ⚠️ 2nd 'Next' not found — trying Post directly")

            time.sleep(5)

            # ── Step 8: Click "Post" on the final review screen ──
            # VERIFIED: button text='Post' aria='Post' at (70,619)
            log("🚀 Clicking Post ...")
            if not _click_button(["Post", "Share", "Share now", "Publish"], "Post", timeout=30):
                log("   ❌ Could not click Post button")
                ctx.close()
                return {"success": False, "error": "Post button not found or not clickable"}

            # ── Step 9: Wait for post confirmation ──
            # VERIFIED: After posting, Facebook may redirect to /reel/{id} or
            # back to feed / professional_dashboard
            log("⏳ Waiting for post confirmation ...")
            confirmed = False
            reel_id = None
            reel_url = None

            for i in range(120):  # up to 2 minutes
                try:
                    current_url = page.url

                    # Check URL for /reel/ pattern
                    reel_match = re.search(r'/reel/(\d+)', current_url)
                    if reel_match:
                        reel_id = reel_match.group(1)
                        reel_url = current_url
                        confirmed = True
                        log(f"   ✓ Video published! ID: {reel_id}")
                        break

                    # Check for redirect to professional dashboard
                    if "professional_dashboard" in current_url.lower():
                        confirmed = True
                        log("   ✓ Redirected to professional dashboard (post submitted)")
                        for link in page.query_selector_all('a[href*="/reel/"]'):
                            href = link.get_attribute("href") or ""
                            m = re.search(r'/reel/(\d+)', href)
                            if m:
                                reel_id = m.group(1)
                                reel_url = href
                                break
                        break

                    # Check body text for success messages
                    try:
                        body = (page.inner_text("body") or "").lower()
                        if any(phrase in body for phrase in [
                            "successfully been shared",
                            "your post has been shared",
                            "reel shared",
                            "post published",
                            "your reel is",
                            "shared to your",
                            "your video is",
                        ]):
                            confirmed = True
                            for link in page.query_selector_all('a[href*="/reel/"]'):
                                href = link.get_attribute("href") or ""
                                m = re.search(r'/reel/(\d+)', href)
                                if m:
                                    reel_id = m.group(1)
                                    reel_url = href
                                    break
                            log("   ✓ Post confirmed (success message detected)")
                            break
                    except:
                        pass

                    # Check if the upload dialog/form disappeared (post was submitted)
                    if i > 10:
                        try:
                            post_btn = page.query_selector('[aria-label="Post"][role="button"]')
                            if not post_btn or not post_btn.is_visible():
                                # The Post button is gone — form submitted
                                confirmed = True
                                log("   ✓ Post dialog closed (video submitted)")
                                break
                        except:
                            pass

                except Exception:
                    pass

                if i % 15 == 0 and i > 0:
                    log(f"   ... waiting ({i}s)")
                time.sleep(1)

            time.sleep(3)

            # ── Step 10: Click "Not now" if a popup appears (e.g. boost/promote) ──
            for _nnattempt in range(10):
                try:
                    dismissed = page.evaluate("""
                        () => {
                            // Look for "Not now" in buttons / links / role=button
                            const els = document.querySelectorAll(
                                '[role="button"], button, a, [role="link"]'
                            );
                            for (const el of els) {
                                const txt = (el.textContent || '').trim().toLowerCase();
                                const lbl = (el.getAttribute('aria-label') || '').toLowerCase();
                                if (txt === 'not now' || lbl === 'not now') {
                                    const rect = el.getBoundingClientRect();
                                    if (rect.width > 0 && rect.height > 0) {
                                        el.click();
                                        return true;
                                    }
                                }
                            }
                            return false;
                        }
                    """)
                    if dismissed:
                        log("   ✓ Clicked 'Not now' to dismiss popup")
                        time.sleep(2)
                        break
                except Exception:
                    pass
                time.sleep(1)

            time.sleep(2)

            try:
                ctx.close()
            except Exception:
                pass

            if confirmed:
                log("✅ Facebook video uploaded!")
                result = {"success": True}
                if reel_id:
                    result["reel_id"] = reel_id
                    result["url"] = reel_url or f"https://www.facebook.com/reel/{reel_id}"
                    log(f"   URL: {result['url']}")
                return result
            else:
                log("⚠️ Post clicked but confirmation not detected — video likely posted")
                return {"success": True, "note": "confirmation unclear, check manually"}

        except Exception as e:
            logger.exception("Facebook upload error")
            try:
                if ctx:
                    ctx.close()
            except Exception:
                pass
            return {"success": False, "error": str(e)}


# ─────────────────────────────────────────────────────────────────────
# Manager
# ─────────────────────────────────────────────────────────────────────

class FacebookManager:
    """Manage Facebook Page authentication and uploads."""

    def __init__(self):
        self.pages: Dict[str, FacebookUploader] = {}

    def list_pages(self) -> List[str]:
        return sorted(p.stem for p in CREDENTIALS_DIR.glob("*.json"))

    def ensure_authenticated(self, page_name: str) -> bool:
        auth = FacebookAuthenticator(page_name)
        if auth.is_authenticated():
            return True
        return auth.authenticate()

    def upload_video(
        self,
        page_name: str,
        video_path: str,
        description: str,
        title: str = "",
        hashtags: Optional[List[str]] = None,
    ) -> Dict:
        if not self.ensure_authenticated(page_name):
            return {"success": False, "error": f"Page '{page_name}' not authenticated"}

        uploader = FacebookUploader(page_name)
        opts = FBUploadOptions(
            description=description,
            title=title,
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
        print("  python -m pipeline.facebook_uploader auth [page_name]")
        print("  python -m pipeline.facebook_uploader list")
        print('  python -m pipeline.facebook_uploader upload <video> <description> [page_name]')
        sys.exit(0)

    cmd = sys.argv[1]
    if cmd == "auth":
        name = sys.argv[2] if len(sys.argv) > 2 else "default"
        FacebookAuthenticator(name).authenticate()
    elif cmd == "list":
        mgr = FacebookManager()
        pages = mgr.list_pages()
        print(f"Authenticated pages: {pages or '(none)'}")
    elif cmd == "upload":
        vpath = sys.argv[2]
        desc = sys.argv[3]
        pname = sys.argv[4] if len(sys.argv) > 4 else "default"
        result = FacebookManager().upload_video(pname, vpath, desc)
        print(result)
