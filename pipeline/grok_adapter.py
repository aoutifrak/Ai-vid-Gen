"""
grok_adapter.py — Botasaurus browser automation for Grok /imagine video generation.

Uses a persistent Chrome profile (botasaurus ``profile`` parameter) to retain
authentication state across runs — no manual cookie injection needed.

Two flows:
  1. Login:  open grok.com in a profiled browser, wait for user to log in,
             then close.  The Chrome profile keeps all cookies/state.
  2. Generate: reopen the same profile → grok.com/imagine → type prompt →
             submit → poll for generated video → download mp4.
"""

from __future__ import annotations

import logging
import time
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

GROK_URL = "https://grok.com"
GROK_IMAGINE_URL = f"{GROK_URL}/imagine"
PROFILE_NAME = "grok_session"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _dismiss_overlays(driver):
    """Dismiss cookie banners, modals, popups — anything blocking the page."""
    try:
        driver.run_js("""
            (function(){
                // Cookie / consent banners
                const consentSels = [
                    'button[id*="accept"]','button[id*="cookie"]','button[id*="consent"]',
                    '[class*="cookie"] button','[class*="consent"] button',
                ];
                for (const s of consentSels)
                    for (const el of document.querySelectorAll(s))
                        if (el.offsetParent) { el.click(); return; }
                for (const b of document.querySelectorAll('button,a')) {
                    const t = b.textContent.trim().toLowerCase();
                    if (b.offsetParent && (t==='accept all'||t==='ok'||t==='got it'||t==='agree'))
                        { b.click(); return; }
                }
                // Close / dismiss buttons
                const closeSels = [
                    'button[aria-label="Close"]','button[aria-label="close"]',
                    'button[aria-label="Dismiss"]','[data-testid="close"]',
                ];
                for (const s of closeSels)
                    for (const el of document.querySelectorAll(s))
                        if (el.offsetParent) { el.click(); return; }
            })();
        """)
    except Exception:
        pass


def _is_logged_in(driver) -> bool:
    """Return True if the Grok page shows a logged-in state."""
    return bool(driver.run_js("""
        // If sign-in / log-in buttons are visible → NOT logged in
        for (const el of document.querySelectorAll('a, button, span')) {
            const t = el.textContent.trim().toLowerCase();
            if ((t === 'sign in' || t === 'log in' || t === 'sign up')
                && el.offsetParent !== null) return false;
        }
        // If the prompt editor exists → logged in
        if (document.querySelector('div.tiptap[contenteditable="true"]')) return true;
        if (document.querySelector('div.ProseMirror[contenteditable="true"]')) return true;
        // Fallback: settings / notifications buttons only appear when authed
        if (document.querySelector('button[aria-label="Settings"]')) return true;
        if (document.querySelector('button[aria-label="Notifications alt+T"]')) return true;
        return false;
    """))


# ---------------------------------------------------------------------------
# Flow 1: Manual login (persistent profile)
# ---------------------------------------------------------------------------

def botasaurus_grok_login() -> bool:
    """Open grok.com in a profiled browser and wait for the user to log in.

    The Chrome profile ``grok_session`` persists all cookies and session
    data to disk automatically — no cookie extraction needed.

    Returns True if login was detected, False on timeout.
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return False

    login_ok = False

    @browser(
        headless=False,
        profile=PROFILE_NAME,
        reuse_driver=False,
        wait_for_complete_page_load=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _login_task(driver: Driver, data):
        nonlocal login_ok

        logger.info("Opening Grok for manual login (profile=%s)...", PROFILE_NAME)
        driver.google_get(GROK_URL, bypass_cloudflare=True)
        driver.sleep(4)
        _dismiss_overlays(driver)

        # Check if already logged in from a previous session
        if _is_logged_in(driver):
            logger.info("Already logged in (session restored from profile)")
            login_ok = True
            return

        print("\n" + "=" * 60)
        print("  GROK LOGIN")
        print("  Please log in to Grok in the browser window.")
        print("  The pipeline will continue automatically once")
        print("  login is detected.")
        print("=" * 60 + "\n")

        max_wait = 300
        elapsed = 0
        while elapsed < max_wait:
            if _is_logged_in(driver):
                logger.info("Login detected!")
                driver.sleep(2)
                login_ok = True
                return
            driver.sleep(3)
            elapsed += 3
            if elapsed % 30 == 0:
                print(f"  Waiting for login... ({elapsed}s / {max_wait}s)")

        logger.warning("Login wait timed out after %ds", max_wait)

    try:
        _login_task()
    except Exception as e:
        logger.error("Grok login flow error: %s", e)

    return login_ok


# ---------------------------------------------------------------------------
# Flow 2: Generate video via /imagine
# ---------------------------------------------------------------------------

def botasaurus_grok_generate_video(
    prompt: str,
    output_dir: str = "",
) -> dict:
    """Open grok.com/imagine with the saved profile, type *prompt*, submit,
    wait for the video to generate, and download it.

    Returns dict:
        status: "success" | "failed"
        video_path: local path (on success)
        video_url: remote URL (if found)
        prompt: the prompt used
        reason: error description (on failure)
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return {"status": "failed", "prompt": prompt, "reason": str(e)}

    dl_dir = Path(output_dir) if output_dir else Path(__file__).resolve().parent.parent / "data" / "temp_clips"
    dl_dir.mkdir(parents=True, exist_ok=True)

    @browser(
        headless=False,
        profile=PROFILE_NAME,
        reuse_driver=False,
        wait_for_complete_page_load=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _video_task(driver: Driver, data):
        _prompt = data["prompt"]

        # ── 1. Navigate to /imagine ──────────────────────────────────
        logger.info("Step 1: Opening %s ...", GROK_IMAGINE_URL)
        driver.google_get(GROK_IMAGINE_URL, bypass_cloudflare=True)
        driver.sleep(5)
        _dismiss_overlays(driver)

        # ── 2. Verify auth ──────────────────────────────────────────
        if not _is_logged_in(driver):
            logger.warning("Not logged in — run with --auth-grok first")
            return {"status": "failed", "prompt": _prompt, "reason": "auth_expired"}

        logger.info("Step 2: Logged in ✓")

        # ── 3. Find the TipTap prompt editor and type the prompt ────
        logger.info("Step 3: Typing prompt into editor...")
        editor_ready = False
        for _ in range(20):
            editor_ready = driver.run_js("""
                const ed = document.querySelector('div.tiptap[contenteditable="true"]')
                         || document.querySelector('div.ProseMirror[contenteditable="true"]')
                         || document.querySelector('div[contenteditable="true"]');
                return !!(ed && ed.offsetParent !== null);
            """)
            if editor_ready:
                break
            _dismiss_overlays(driver)
            driver.sleep(1.5)

        if not editor_ready:
            driver.save_screenshot(str(dl_dir / "debug_no_editor.png"))
            return {"status": "failed", "prompt": _prompt, "reason": "Prompt editor not found"}

        # Type into the TipTap / ProseMirror contenteditable div.
        # We focus it, clear it, then use document.execCommand('insertText')
        # which is the standard way to inject text into contenteditable and
        # have the framework (TipTap/ProseMirror) notice the change.
        typed = driver.run_js("""
            const ed = document.querySelector('div.tiptap[contenteditable="true"]')
                     || document.querySelector('div.ProseMirror[contenteditable="true"]')
                     || document.querySelector('div[contenteditable="true"]');
            if (!ed) return 'not_found';
            ed.focus();
            // Clear existing content
            if (ed.innerText.trim()) {
                document.execCommand('selectAll', false, null);
                document.execCommand('delete', false, null);
            }
            // Insert the prompt text
            document.execCommand('insertText', false, args.text);
            return 'ok';
        """, {"text": _prompt})

        if typed != "ok":
            logger.warning("execCommand insertText returned %s — trying fallback", typed)
            # Fallback: set innerHTML directly and dispatch input event
            driver.run_js("""
                const ed = document.querySelector('div.tiptap[contenteditable="true"]')
                         || document.querySelector('div.ProseMirror[contenteditable="true"]')
                         || document.querySelector('div[contenteditable="true"]');
                if (ed) {
                    ed.innerHTML = '<p>' + args.text + '</p>';
                    ed.dispatchEvent(new Event('input', {bubbles: true}));
                }
            """, {"text": _prompt})

        driver.sleep(1.5)
        logger.info("Prompt typed ✓")

        # ── 4. Click the Submit button ──────────────────────────────
        logger.info("Step 4: Submitting prompt...")

        # Wait for submit button to become enabled (it starts disabled
        # until text is entered)
        submit_clicked = False
        for _ in range(10):
            submit_clicked = driver.run_js("""
                const btn = document.querySelector('button[aria-label="Submit"]')
                          || document.querySelector('button[type="submit"]');
                if (btn && btn.offsetParent !== null && !btn.disabled) {
                    btn.click();
                    return true;
                }
                return false;
            """)
            if submit_clicked:
                break
            driver.sleep(1)

        if not submit_clicked:
            # Last resort: press Enter in the editor
            logger.info("Submit button unavailable — pressing Enter...")
            driver.run_js("""
                const ed = document.querySelector('div.tiptap[contenteditable="true"]')
                         || document.querySelector('div.ProseMirror[contenteditable="true"]')
                         || document.querySelector('div[contenteditable="true"]');
                if (ed) {
                    ed.focus();
                    ed.dispatchEvent(new KeyboardEvent('keydown', {
                        key:'Enter', code:'Enter', keyCode:13, bubbles:true
                    }));
                }
            """)

        driver.sleep(3)
        _dismiss_overlays(driver)
        logger.info("Prompt submitted ✓")

        # ── 5. Record existing video URLs so we can detect the NEW one ─
        existing_urls = set(driver.run_js("""
            return [...document.querySelectorAll('video[src]')]
                .map(v => v.src)
                .filter(s => s.startsWith('http'));
        """) or [])
        logger.info("Existing videos on page: %d", len(existing_urls))

        # ── 6. Poll for the newly generated video ───────────────────
        logger.info("Step 5: Waiting for video to generate...")
        max_wait = 600  # 10 min
        poll = 5
        elapsed = 0

        while elapsed < max_wait:
            # Check for error / rate-limit
            err = driver.run_js("""
                for (const el of document.querySelectorAll('[role="alert"], [class*="error"]')) {
                    const t = el.textContent.trim();
                    if (t && t.length > 5 && t.length < 300 && el.offsetParent) return t;
                }
                for (const el of document.querySelectorAll('span,p,div')) {
                    const t = el.textContent.trim().toLowerCase();
                    if ((t.includes('rate limit') || t.includes('too many requests'))
                        && t.length < 200 && el.offsetParent) return 'rate_limited:' + t;
                }
                return '';
            """)
            if err:
                if "rate_limited:" in str(err):
                    return {"status": "failed", "prompt": _prompt,
                            "reason": "rate_limited", "rate_limited": True}
                logger.warning("Page error: %s", err)

            # Look for a NEW video element with a direct URL
            new_video = driver.run_js("""
                const existing = new Set(args.existing);
                for (const v of document.querySelectorAll('video[src]')) {
                    const s = v.src;
                    if (s && s.startsWith('http') && !existing.has(s)) return s;
                }
                return '';
            """, {"existing": list(existing_urls)})

            if new_video:
                logger.info("New video URL found: %s", new_video[:120])
                # Download the mp4
                output_file = dl_dir / f"grok_{int(time.time())}.mp4"
                try:
                    req = urllib.request.Request(new_video, headers={
                        "User-Agent": "Mozilla/5.0",
                        "Referer": GROK_URL,
                    })
                    with urllib.request.urlopen(req, timeout=120) as resp:
                        with open(output_file, "wb") as f:
                            while True:
                                chunk = resp.read(65536)
                                if not chunk:
                                    break
                                f.write(chunk)

                    if output_file.exists() and output_file.stat().st_size > 10_000:
                        logger.info("Downloaded video: %s (%d bytes)",
                                    output_file.name, output_file.stat().st_size)
                        return {
                            "status": "success",
                            "video_path": str(output_file),
                            "video_url": new_video,
                            "prompt": _prompt,
                        }
                    else:
                        logger.warning("Downloaded file too small — retrying...")
                        if output_file.exists():
                            output_file.unlink()
                except Exception as e:
                    logger.warning("Download failed: %s — will retry", e)

            # Show progress
            if elapsed % 30 == 0 and elapsed > 0:
                generating = driver.run_js("""
                    for (const el of document.querySelectorAll('[class*="animate-spin"],[class*="animate-pulse"],[class*="loading"],[class*="spinner"]'))
                        if (el.offsetParent) return true;
                    for (const el of document.querySelectorAll('span,p,div')) {
                        const t = el.textContent.trim().toLowerCase();
                        if ((t.includes('generating')||t.includes('creating')||t.includes('processing'))
                            && t.length < 100 && el.offsetParent) return true;
                    }
                    return false;
                """)
                if generating:
                    logger.info("Video generating... (%ds elapsed)", elapsed)
                else:
                    logger.info("Waiting for video... (%ds elapsed)", elapsed)

            driver.sleep(poll)
            elapsed += poll

        # Timed out
        driver.save_screenshot(str(dl_dir / "debug_generation_timeout.png"))
        return {"status": "failed", "prompt": _prompt,
                "reason": "Generation timed out after 10 minutes"}

    try:
        result = _video_task({"prompt": prompt})
        if isinstance(result, dict):
            return result
        return {"status": "failed", "prompt": prompt,
                "reason": "Unexpected result from browser task"}
    except Exception as e:
        logger.error("Grok generate_video error: %s", e)
        return {"status": "failed", "prompt": prompt, "reason": str(e)}


def profile_exists() -> bool:
    """Return True if the persistent Grok profile directory exists and has data."""
    from botasaurus_driver.driver_utils import convert_to_absolute_profile_path
    p = Path(convert_to_absolute_profile_path(PROFILE_NAME))
    return p.exists() and any(p.iterdir())
