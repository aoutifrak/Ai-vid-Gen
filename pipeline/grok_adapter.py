"""
grok_adapter.py — Botasaurus browser automation for Grok login & video generation.

Provides two main flows:
  1. Manual login: opens grok.com, waits for user to log in, captures cookies.
  2. Video generation: injects saved cookies, navigates to /imagine,
     submits a prompt, polls for the generated video, and downloads it.

Uses the same botasaurus @browser decorator pattern as botasaurus_adapter.py.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

GROK_URL = "https://grok.com"
GROK_IMAGINE_PATH = "/imagine"

# ---------------------------------------------------------------------------
# Shared JS helpers (same pattern as botasaurus_adapter.py)
# ---------------------------------------------------------------------------

_ACCEPT_COOKIES_JS = """
(function() {
    const selectors = [
        'button[id*="accept"]', 'button[id*="cookie"]', 'button[id*="consent"]',
        'a[id*="accept"]', '[class*="cookie"] button', '[class*="consent"] button',
        '[data-testid*="accept"]', '[data-testid*="cookie"]',
    ];
    for (const sel of selectors) {
        for (const el of document.querySelectorAll(sel)) {
            if (el.offsetParent !== null) { el.click(); return 'clicked:' + sel; }
        }
    }
    for (const b of document.querySelectorAll('button, a')) {
        const t = b.textContent.trim().toLowerCase();
        if ((t.includes('accept') || t === 'ok' || t === 'got it' || t === 'agree')
            && (t.includes('cookie') || t.includes('consent') || t.length < 30)
            && b.offsetParent !== null) {
            b.click();
            return 'clicked:text=' + t;
        }
    }
    return 'none';
})()
"""

_DISMISS_POPUP_JS = """
(function() {
    // Dismiss any overlay / modal / popup by clicking close buttons
    const closeSelectors = [
        'button[aria-label="Close"]', 'button[aria-label="close"]',
        'button[aria-label="Dismiss"]', '[data-testid="close"]',
        '.modal-close', '.popup-close', '.overlay-close',
    ];
    for (const sel of closeSelectors) {
        for (const el of document.querySelectorAll(sel)) {
            if (el.offsetParent !== null) { el.click(); return 'closed:' + sel; }
        }
    }
    // Fallback: close buttons by text
    for (const b of document.querySelectorAll('button, a, span')) {
        const t = b.textContent.trim();
        if ((t === '×' || t === 'X' || t === 'Close' || t === 'Dismiss' || t === 'Skip')
            && b.offsetParent !== null) {
            b.click();
            return 'closed:text=' + t;
        }
    }
    return 'none';
})()
"""


def _accept_cookies(driver):
    """Dismiss cookie consent banners."""
    try:
        result = driver.run_js(_ACCEPT_COOKIES_JS)
        if result and result != "none":
            logger.info("Cookie banner dismissed: %s", result)
            driver.sleep(1)
    except Exception:
        pass


def _dismiss_popups(driver):
    """Close any overlays, modals, or popups."""
    try:
        result = driver.run_js(_DISMISS_POPUP_JS)
        if result and result != "none":
            logger.info("Popup dismissed: %s", result)
            driver.sleep(1)
    except Exception:
        pass


def _js_set_input(driver, selector: str, text: str):
    """Set an input or textarea value via native JS setter (React-compatible)."""
    result = driver.run_js("""
        const el = document.querySelector(args.sel);
        if (!el) return 'not_found';
        el.focus();
        const proto = el.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        nativeSetter.call(el, args.text);
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        return 'ok';
    """, {"sel": selector, "text": text})
    if result != 'ok':
        logger.warning("_js_set_input(%s): %s — fallback type", selector, result)
        try:
            driver.type(selector, text)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Flow 1: Manual login — open grok.com, wait for user to log in
# ---------------------------------------------------------------------------

def botasaurus_grok_login() -> list[dict]:
    """Open grok.com in a visible browser and wait for the user to log in.

    Returns the captured cookies after login is detected, or empty list
    if the user closes the browser without logging in.
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return []

    captured_cookies: list[dict] = []

    @browser(
        headless=False,
        reuse_driver=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _login_task(driver: Driver, data):
        nonlocal captured_cookies

        logger.info("Opening Grok for manual login...")
        driver.google_get(GROK_URL, bypass_cloudflare=True)
        driver.sleep(3)
        _accept_cookies(driver)

        print("\n" + "=" * 60)
        print("  GROK LOGIN")
        print("  Please log in to Grok in the browser window.")
        print("  The pipeline will continue automatically once")
        print("  login is detected.")
        print("=" * 60 + "\n")

        # Poll for login completion (max 5 minutes)
        max_wait = 300
        poll_interval = 3
        elapsed = 0

        while elapsed < max_wait:
            is_logged_in = driver.run_js("""
                // Check for signs of being logged in on grok.com:
                // 1. User avatar/profile element
                // 2. Absence of "Sign in" / "Log in" buttons
                // 3. Presence of chat/prompt interface

                // Check for sign-in buttons (means NOT logged in)
                for (const el of document.querySelectorAll('a, button, span')) {
                    const t = el.textContent.trim().toLowerCase();
                    if ((t === 'sign in' || t === 'log in' || t === 'login' || t === 'sign up')
                        && el.offsetParent !== null) {
                        return false;
                    }
                }

                // Check for user avatar or profile indicators
                const avatarSels = [
                    'img[alt*="avatar"]', 'img[alt*="profile"]',
                    '[data-testid="UserAvatar"]', '[aria-label*="Account"]',
                    '[aria-label*="Profile"]', '[aria-label*="profile"]',
                    'button[aria-label*="menu"]',
                ];
                for (const sel of avatarSels) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetParent !== null) return true;
                }

                // Check for chat/prompt textarea (logged-in view)
                const promptSels = [
                    'textarea', 'div[contenteditable="true"]',
                    '[data-testid="tweetTextarea"]',
                ];
                for (const sel of promptSels) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetParent !== null) return true;
                }

                return false;
            """)

            if is_logged_in:
                logger.info("Login detected! Capturing cookies...")
                driver.sleep(2)  # Brief pause for cookies to settle

                try:
                    captured_cookies = driver.get_cookies()
                except Exception:
                    # Fallback: extract cookies via JS
                    raw = driver.run_js("return document.cookie;")
                    if raw:
                        captured_cookies = [
                            {"name": p.split("=")[0].strip(), "value": p.split("=", 1)[1].strip(),
                             "domain": ".grok.com", "path": "/"}
                            for p in raw.split(";") if "=" in p
                        ]

                logger.info("Captured %d cookies from Grok session", len(captured_cookies))
                return captured_cookies

            driver.sleep(poll_interval)
            elapsed += poll_interval

            if elapsed % 30 == 0:
                print(f"  Waiting for login... ({elapsed}s elapsed, {max_wait - elapsed}s remaining)")

        logger.warning("Login wait timed out after %ds", max_wait)
        return []

    try:
        _login_task()
    except Exception as e:
        logger.error("Grok login flow error: %s", e)

    return captured_cookies


# ---------------------------------------------------------------------------
# Flow 2: Generate video — inject cookies, submit prompt to /imagine
# ---------------------------------------------------------------------------

def botasaurus_grok_generate_video(
    cookies: list[dict],
    prompt: str,
    output_dir: str = "",
) -> dict:
    """Navigate to Grok /imagine, submit a prompt, and download the video.

    Args:
        cookies: Saved Grok auth cookies to inject.
        prompt: The video generation prompt.
        output_dir: Directory to save the downloaded video.

    Returns dict with keys:
        status: "success" | "failed"
        video_path: local path (if success)
        video_url: URL of video (if found)
        prompt: the prompt used
        reason: error reason (if failed)
    """
    try:
        from botasaurus.browser import browser, Driver
    except Exception as e:
        logger.error("Botasaurus unavailable: %s", e)
        return {"status": "failed", "prompt": prompt, "reason": f"Botasaurus unavailable: {e}"}

    dl_dir = Path(output_dir) if output_dir else Path(__file__).resolve().parent.parent / "data" / "temp_clips"
    dl_dir.mkdir(parents=True, exist_ok=True)

    @browser(
        headless=False,
        reuse_driver=False,
        close_on_crash=True,
        raise_exception=True,
        output=None,
    )
    def _video_task(driver: Driver, data):
        _cookies = data["cookies"]
        _prompt = data["prompt"]

        # ── Step 1: Load Grok and inject cookies ──
        logger.info("Step 1: Opening Grok and injecting cookies...")
        driver.google_get(GROK_URL, bypass_cloudflare=True)
        driver.sleep(3)

        # Inject saved auth cookies
        for cookie in _cookies:
            try:
                c = {
                    "name": cookie.get("name", ""),
                    "value": cookie.get("value", ""),
                    "domain": cookie.get("domain", ".grok.com"),
                    "path": cookie.get("path", "/"),
                }
                if cookie.get("httpOnly"):
                    c["httpOnly"] = True
                if cookie.get("secure"):
                    c["secure"] = True
                driver.add_cookie(c)
            except Exception as e:
                logger.debug("Cookie inject warning: %s", e)

        # ── Step 2: Navigate to /imagine ──
        logger.info("Step 2: Navigating to /imagine...")
        driver.get(f"{GROK_URL}{GROK_IMAGINE_PATH}")
        driver.sleep(4)
        _accept_cookies(driver)
        _dismiss_popups(driver)

        # ── Step 3: Check if logged in ──
        is_auth = driver.run_js("""
            for (const el of document.querySelectorAll('a, button, span')) {
                const t = el.textContent.trim().toLowerCase();
                if ((t === 'sign in' || t === 'log in' || t === 'login')
                    && el.offsetParent !== null) return false;
            }
            return true;
        """)
        if not is_auth:
            logger.warning("Grok cookies expired — not logged in")
            return {"status": "failed", "prompt": _prompt, "reason": "auth_expired"}

        # ── Step 4: Find prompt input and type the prompt ──
        logger.info("Step 3: Typing prompt...")
        prompt_sel = None
        for _ in range(15):
            prompt_sel = driver.run_js("""
                // Look for the /imagine prompt input
                const sels = [
                    'textarea[placeholder*="escribe"]',
                    'textarea[placeholder*="Describe"]',
                    'textarea[placeholder*="imagine"]',
                    'textarea[placeholder*="prompt"]',
                    'textarea[placeholder*="Create"]',
                    'textarea[placeholder*="Generate"]',
                    'textarea',
                    'div[contenteditable="true"]',
                    'input[type="text"]',
                ];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el && el.offsetParent !== null) return s;
                }
                return '';
            """)
            if prompt_sel:
                break
            _dismiss_popups(driver)
            driver.sleep(2)

        if not prompt_sel:
            driver.save_screenshot(str(dl_dir / "debug_no_prompt_field.png"))
            return {"status": "failed", "prompt": _prompt, "reason": "Prompt input field not found"}

        logger.info("Prompt field found: %s", prompt_sel)
        _js_set_input(driver, prompt_sel, _prompt)
        driver.sleep(1)

        # ── Step 5: Submit the prompt ──
        logger.info("Step 4: Submitting prompt...")
        submitted = driver.run_js("""
            // Look for submit/generate button
            const btnTexts = ['generate', 'create', 'submit', 'imagine', 'go', 'send'];
            for (const btn of document.querySelectorAll('button')) {
                const t = btn.textContent.trim().toLowerCase();
                if (btnTexts.some(kw => t.includes(kw))
                    && btn.offsetParent !== null && !btn.disabled) {
                    btn.click();
                    return 'clicked:' + t;
                }
            }
            // Fallback: look for submit button by icon (arrow, send icon)
            for (const btn of document.querySelectorAll('button[type="submit"]')) {
                if (btn.offsetParent !== null && !btn.disabled) {
                    btn.click();
                    return 'clicked:submit-type';
                }
            }
            // Fallback: try aria-label
            for (const btn of document.querySelectorAll('button[aria-label]')) {
                const label = btn.getAttribute('aria-label').toLowerCase();
                if (btnTexts.some(kw => label.includes(kw))
                    && btn.offsetParent !== null && !btn.disabled) {
                    btn.click();
                    return 'clicked:aria=' + label;
                }
            }
            return 'none';
        """)

        if submitted == 'none':
            # Try pressing Enter in the prompt field
            logger.info("No submit button found — trying Enter key...")
            driver.run_js("""
                const el = document.querySelector(args.sel);
                if (el) {
                    el.focus();
                    el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}));
                }
            """, {"sel": prompt_sel})
            driver.sleep(1)
        else:
            logger.info("Prompt submitted: %s", submitted)

        driver.sleep(3)
        _dismiss_popups(driver)

        # ── Step 6: Wait for video generation ──
        logger.info("Step 5: Waiting for video generation...")
        video_url = None
        max_generation_wait = 600  # 10 minutes max
        poll_interval = 5
        elapsed = 0

        while elapsed < max_generation_wait:
            # Check for error messages
            error_msg = driver.run_js("""
                for (const el of document.querySelectorAll('.error, [class*="error"], [role="alert"]')) {
                    const t = el.textContent.trim();
                    if (t && t.length > 5 && t.length < 300 && el.offsetParent !== null) return t;
                }
                // Check for rate limit messages
                for (const el of document.querySelectorAll('*')) {
                    const t = el.textContent.trim().toLowerCase();
                    if ((t.includes('rate limit') || t.includes('too many') || t.includes('try again later'))
                        && t.length < 200 && el.offsetParent !== null) return 'rate_limited:' + t;
                }
                return '';
            """)

            if error_msg:
                if error_msg.startswith("rate_limited:"):
                    return {"status": "failed", "prompt": _prompt, "reason": "rate_limited",
                            "rate_limited": True}
                logger.warning("Error on page: %s", error_msg)

            # Look for video element or download link
            video_info = driver.run_js("""
                // Check for <video> elements
                for (const v of document.querySelectorAll('video')) {
                    if (v.src && v.src.startsWith('http')) return {type: 'video_src', url: v.src};
                    for (const s of v.querySelectorAll('source')) {
                        if (s.src && s.src.startsWith('http')) return {type: 'source_src', url: s.src};
                    }
                }

                // Check for video in blob URLs (need to find download link instead)
                for (const v of document.querySelectorAll('video')) {
                    if (v.src && v.src.startsWith('blob:')) {
                        // Look for a download button near the video
                        const parent = v.closest('[class]') || v.parentElement;
                        if (parent) {
                            for (const a of parent.querySelectorAll('a[href], button[data-url]')) {
                                const href = a.href || a.getAttribute('data-url');
                                if (href && href.startsWith('http') && (href.includes('.mp4') || href.includes('video')))
                                    return {type: 'download_link', url: href};
                            }
                        }
                        return {type: 'blob', url: v.src};
                    }
                }

                // Check for download links anywhere
                for (const a of document.querySelectorAll('a[href]')) {
                    const href = a.href;
                    const text = a.textContent.trim().toLowerCase();
                    if (href && (text.includes('download') || a.hasAttribute('download'))
                        && (href.includes('.mp4') || href.includes('video'))) {
                        return {type: 'download_a', url: href};
                    }
                }

                // Check for video URL in data attributes
                for (const el of document.querySelectorAll('[data-video-url], [data-src]')) {
                    const url = el.getAttribute('data-video-url') || el.getAttribute('data-src');
                    if (url && url.startsWith('http')) return {type: 'data_attr', url: url};
                }

                return null;
            """)

            if video_info and isinstance(video_info, dict):
                video_url = video_info.get("url", "")
                vid_type = video_info.get("type", "")
                logger.info("Video found (%s): %s", vid_type, video_url[:100])

                if vid_type == "blob":
                    # For blob URLs, try to find a download mechanism
                    logger.info("Blob URL detected — looking for download button...")
                    dl_result = driver.run_js("""
                        // Look for download buttons
                        for (const btn of document.querySelectorAll('button, a')) {
                            const t = btn.textContent.trim().toLowerCase();
                            const label = (btn.getAttribute('aria-label') || '').toLowerCase();
                            if ((t.includes('download') || label.includes('download'))
                                && btn.offsetParent !== null) {
                                btn.click();
                                return 'clicked:' + (t || label);
                            }
                        }
                        // Try right-click context menu approach via JS
                        return 'no_download_btn';
                    """)
                    logger.info("Download button: %s", dl_result)

                    if dl_result != "no_download_btn":
                        # Wait for download to start
                        driver.sleep(5)
                        # Check for downloaded file
                        downloaded = _find_latest_video(dl_dir)
                        if downloaded:
                            return {
                                "status": "success",
                                "video_path": str(downloaded),
                                "video_url": video_url,
                                "prompt": _prompt,
                            }

                    # Try to capture blob as a direct download via fetch
                    blob_download = driver.run_js("""
                        const video = document.querySelector('video');
                        if (!video || !video.src.startsWith('blob:')) return null;
                        return new Promise((resolve) => {
                            fetch(video.src)
                                .then(r => r.blob())
                                .then(blob => {
                                    const url = URL.createObjectURL(blob);
                                    const a = document.createElement('a');
                                    a.href = url;
                                    a.download = 'grok_video.mp4';
                                    document.body.appendChild(a);
                                    a.click();
                                    document.body.removeChild(a);
                                    URL.revokeObjectURL(url);
                                    resolve('downloaded');
                                })
                                .catch(e => resolve('error:' + e.message));
                        });
                    """)
                    logger.info("Blob download result: %s", blob_download)
                    driver.sleep(5)

                    downloaded = _find_latest_video(dl_dir)
                    if downloaded:
                        return {
                            "status": "success",
                            "video_path": str(downloaded),
                            "video_url": video_url,
                            "prompt": _prompt,
                        }
                else:
                    # Direct URL — download via urllib
                    output_file = dl_dir / f"grok_{int(time.time())}.mp4"
                    try:
                        req = urllib.request.Request(video_url, headers={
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

                        if output_file.exists() and output_file.stat().st_size > 10000:
                            logger.info("Downloaded video: %s (%d bytes)",
                                        output_file.name, output_file.stat().st_size)
                            return {
                                "status": "success",
                                "video_path": str(output_file),
                                "video_url": video_url,
                                "prompt": _prompt,
                            }
                        else:
                            logger.warning("Downloaded file too small, continuing to poll...")
                            if output_file.exists():
                                output_file.unlink()
                    except Exception as e:
                        logger.warning("Download failed: %s — continuing to poll...", e)

            # Check for "generating" / loading indicators
            is_generating = driver.run_js("""
                // Look for loading/progress indicators
                const indicators = [
                    '[class*="loading"]', '[class*="spinner"]', '[class*="progress"]',
                    '[class*="generating"]', '[role="progressbar"]',
                    'svg[class*="animate"]', '.animate-spin', '.animate-pulse',
                ];
                for (const sel of indicators) {
                    const el = document.querySelector(sel);
                    if (el && el.offsetParent !== null) return true;
                }
                // Check text content
                for (const el of document.querySelectorAll('span, p, div')) {
                    const t = el.textContent.trim().toLowerCase();
                    if ((t.includes('generating') || t.includes('creating') || t.includes('processing'))
                        && t.length < 100 && el.offsetParent !== null) return true;
                }
                return false;
            """)

            if is_generating:
                if elapsed % 30 == 0:
                    logger.info("Video generation in progress... (%ds elapsed)", elapsed)
            elif elapsed > 30:
                # No video, no loading indicator, no error — might be stuck
                if elapsed % 60 == 0:
                    logger.warning("No generation indicator detected at %ds — may be stuck", elapsed)

            driver.sleep(poll_interval)
            elapsed += poll_interval

        # Timed out
        driver.save_screenshot(str(dl_dir / "debug_generation_timeout.png"))
        return {"status": "failed", "prompt": _prompt, "reason": "Generation timed out after 10 minutes"}

    try:
        result = _video_task({"cookies": cookies, "prompt": prompt})
        if isinstance(result, dict):
            return result
        return {"status": "failed", "prompt": prompt, "reason": "Unexpected result from browser task"}
    except Exception as e:
        logger.error("Grok generate_video error: %s", e)
        return {"status": "failed", "prompt": prompt, "reason": str(e)}


def _find_latest_video(directory: Path) -> Optional[Path]:
    """Find the most recently created .mp4 file in a directory."""
    mp4s = sorted(directory.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    for mp4 in mp4s:
        if mp4.stat().st_size > 10000:  # At least 10KB
            return mp4
    return None
