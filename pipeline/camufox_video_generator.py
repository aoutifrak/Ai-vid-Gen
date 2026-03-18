"""
camufox_video_generator.py — Generate video clips via Grok using CamoufFox.

Uses CamoufFox (anti-fingerprint Firefox built on Playwright) with
persistent browser context to bypass Cloudflare and automate Grok's
/imagine page for AI video generation.
"""

import os
import time
import base64
import logging
import subprocess
from pathlib import Path
from typing import Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)

HAS_CAMOUFOX = False
try:
    from camoufox.sync_api import Camoufox
    HAS_CAMOUFOX = True
except ImportError:
    pass


@dataclass
class GenerationResult:
    """Result from a single video clip generation."""
    success: bool
    video_path: str = ""
    error: str = ""
    duration: float = 0.0
    generation_time: float = 0
    prompt_used: str = ""
    summary: str = ""
    rate_limited: bool = False


class CamufoxVideoGenerator:
    """Generate video clips through Grok's /imagine page using CamoufFox."""

    def __init__(
        self,
        profile_name: str = "grok_default",
        headless: bool = True,
        grok_url: str = "https://grok.com",
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
    ):
        self.profile_name = profile_name
        self.headless = headless
        self.grok_url = grok_url
        self.timeout = timeout
        self.max_retries = max_retries

        from pipeline.config import PROJECT_ROOT
        self.project_root = PROJECT_ROOT
        self.data_dir = PROJECT_ROOT / "credentials" / "camoufox_data" / "grok" / profile_name
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        self._camoufox = None
        self._ctx = None
        self._page = None
        self._on_imagine = False
        self._known_video_urls: set = set()

    def _remove_stale_lock(self):
        lock = self.data_dir / ".parentlock"
        if lock.exists():
            try:
                lock.unlink()
            except Exception:
                pass

    def start_browser(self):
        if not HAS_CAMOUFOX:
            raise RuntimeError("CamoufFox not installed. Run: pip install camoufox[geoip] && camoufox fetch")
        if self._ctx is not None:
            return
        logger.info("Starting CamoufFox (headless=%s)...", self.headless)
        self._remove_stale_lock()
        if not self.headless and not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"
        self._camoufox = Camoufox(
            persistent_context=True,
            user_data_dir=str(self.data_dir),
            headless=self.headless,
            humanize=True,
            disable_coop=True,
            locale="en-US",
            i_know_what_im_doing=True,
            window=(1280, 720),
        )
        self._ctx = self._camoufox.__enter__()
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        self._on_imagine = False
        logger.info("CamoufFox started, profile: %s", self.profile_name)

    def stop_browser(self):
        if self._camoufox:
            try:
                self._camoufox.__exit__(None, None, None)
            except Exception:
                pass
            self._camoufox = None
            self._ctx = None
            self._page = None
            self._on_imagine = False
            logger.info("Browser stopped")

    def ensure_browser(self):
        if self._ctx is None or self._page is None:
            self.start_browser()

    def authenticate(self) -> bool:
        if not HAS_CAMOUFOX:
            logger.error("CamoufFox not installed")
            return False
        print("\n🦊 Opening CamoufFox for Grok login ...")
        print("   1) Log in with your SuperGrok / X account")
        print("   2) Make sure you can generate videos on /imagine")
        print("   3) Close the browser window when done\n")
        self._remove_stale_lock()
        if not self.headless and not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"
        cam = None
        try:
            cam = Camoufox(
                persistent_context=True,
                user_data_dir=str(self.data_dir),
                headless=False,
                humanize=True,
                disable_coop=True,
                locale="en-US",
                i_know_what_im_doing=True,
                window=(1280, 720),
            )
            ctx = cam.__enter__()
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(self.grok_url + "/imagine", wait_until="domcontentloaded", timeout=60_000)
            try:
                page.wait_for_event("close", timeout=600_000)
            except Exception:
                pass
            cam.__exit__(None, None, None)
            cam = None
            import json
            marker = self.data_dir / "authenticated.json"
            marker.write_text(json.dumps({
                "profile": self.profile_name,
                "authenticated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, indent=2))
            print("✅ Authentication saved.")
            return True
        except Exception as e:
            logger.error("Auth failed: %s", e)
            return False
        finally:
            if cam:
                try:
                    cam.__exit__(None, None, None)
                except Exception:
                    pass

    def is_authenticated(self) -> bool:
        return (self.data_dir / "authenticated.json").exists()

    def _ensure_on_imagine(self, page):
        if self._on_imagine:
            url = page.url
            if "/imagine" in url:
                return
        imagine_url = self.grok_url.rstrip("/") + "/imagine"
        logger.info("Navigating to %s", imagine_url)
        page.goto(imagine_url, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(4)
        self._wait_for_cloudflare(page)
        try:
            page.wait_for_selector('[contenteditable="true"]', timeout=20_000)
        except Exception:
            logger.warning("Prompt input not found (URL: %s)", page.url)
        self._known_video_urls = self._get_all_video_urls(page)
        self._on_imagine = True

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        reference_frame: Optional[str | Path] = None,
        reference_frames: Optional[list[str | Path]] = None,
        clip_duration: float = 7.0,
    ) -> GenerationResult:
        frames: list[str | Path] = []
        if reference_frames:
            frames = list(reference_frames)
        elif reference_frame:
            frames = [reference_frame]
        try:
            result = self._do_generate(prompt_text, output_path, frames, clip_duration)
        except Exception as e:
            logger.exception("generate_clip error: %s", e)
            result = {"success": False, "error": str(e)}
        return GenerationResult(
            success=result.get("success", False),
            video_path=result.get("video_path", ""),
            error=result.get("error", ""),
            generation_time=result.get("generation_time", 0),
            prompt_used=prompt_text[:500],
            summary=result.get("summary", ""),
            rate_limited=result.get("rate_limited", False),
        )

    def _do_generate(self, prompt_text, output_path, reference_frames: list, clip_duration):
        start_time = time.time()
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        valid_frames = [f for f in reference_frames if Path(f).exists()] if reference_frames else []

        self.ensure_browser()
        page = self._page

        for attempt in range(self.max_retries):
            try:
                logger.info("Generating clip (attempt %d/%d): %s", attempt + 1, self.max_retries, output_path.name)
                self._on_imagine = False
                self._ensure_on_imagine(page)

                if self._needs_login(page):
                    return {"success": False, "error": "Not logged in — run: python main.py --auth"}

                self._select_video_mode(page)

                if valid_frames:
                    self._upload_reference_frames(page, valid_frames)

                before_urls = self._get_all_video_urls(page)
                self._fill_and_submit(page, prompt_text)

                new_url = self._wait_for_new_video(page, before_urls)
                if not new_url:
                    body = page.inner_text("body")[:500]
                    if "rate" in body.lower() or "limit" in body.lower():
                        return {"success": False, "error": "Rate limited", "rate_limited": True}
                    err = "Video generation timed out"
                    logger.warning("Attempt %d: %s", attempt + 1, err)
                    if attempt < self.max_retries - 1:
                        self._on_imagine = False
                        time.sleep(10)
                        continue
                    return {"success": False, "error": err}

                ok = self._download_video(page, new_url, output_path)
                if not ok:
                    if attempt < self.max_retries - 1:
                        time.sleep(5)
                        continue
                    return {"success": False, "error": "Download failed"}

                self._known_video_urls.add(new_url)
                gen_time = time.time() - start_time
                logger.info("✅ Clip generated: %s (%.1fs)", output_path.name, gen_time)
                return {
                    "success": True,
                    "video_path": str(output_path),
                    "generation_time": gen_time,
                    "summary": f"Generated {clip_duration}s clip",
                }
            except Exception as e:
                logger.error("Attempt %d failed: %s", attempt + 1, e)
                if attempt < self.max_retries - 1:
                    self._on_imagine = False
                    time.sleep(5)
                    continue
                return {"success": False, "error": f"All {self.max_retries} attempts failed: {e}", "generation_time": time.time() - start_time}
        return {"success": False, "error": "Exhausted retries"}

    def _wait_for_cloudflare(self, page, timeout=30):
        try:
            body = (page.inner_text("body") or "")[:800].lower()
        except Exception:
            body = ""
        if "challenge" not in body and "cloudflare" not in body:
            return
        logger.info("Cloudflare challenge detected, waiting...")
        for _ in range(timeout):
            time.sleep(1)
            try:
                b = (page.inner_text("body") or "")[:500].lower()
                if "challenge" not in b and "cloudflare" not in b:
                    logger.info("Cloudflare resolved")
                    time.sleep(2)
                    return
            except Exception:
                continue

    def _needs_login(self, page) -> bool:
        url = page.url.lower()
        if "/login" in url or "/signin" in url or "/auth/" in url:
            return True
        inp = page.query_selector('[contenteditable="true"].tiptap, .ProseMirror[contenteditable]')
        return inp is None

    def _select_video_mode(self, page):
        try:
            btn = page.query_selector('button[aria-label="Model select"]')
            if not btn or not btn.is_visible():
                return
            text = (btn.inner_text() or "").strip()
            if "Video" in text:
                return
            btn.click()
            time.sleep(1)
            for sel in [
                '[data-radix-collection-item]:has-text("Video")',
                '[role="menuitem"]:has-text("Video")',
                '[role="option"]:has-text("Video")',
            ]:
                opt = page.query_selector(sel)
                if opt and opt.is_visible():
                    opt.click()
                    time.sleep(1)
                    logger.info("Selected Video mode")
                    return
            items = page.query_selector_all('[data-radix-collection-item], [role="menuitem"], [role="option"]')
            for item in items:
                try:
                    t = (item.inner_text() or "").strip()
                    if "Video" in t or "video" in t:
                        item.evaluate("el => el.click()")
                        time.sleep(1)
                        return
                except Exception:
                    continue
            page.keyboard.press("Escape")
            time.sleep(0.5)
        except Exception as e:
            logger.warning("select_video_mode error: %s", e)

    def _upload_reference_frames(self, page, frame_paths: list) -> bool:
        paths = [str(Path(fp)) for fp in frame_paths if Path(fp).exists()]
        if not paths:
            logger.error("No valid reference frames to upload")
            return False
        uploaded = False
        try:
            fi = page.query_selector('input[type="file"]')
            if fi:
                fi.set_input_files(paths)
                uploaded = True
            else:
                for sel in ['button[aria-label="Attach"]', 'button[aria-label="Upload image"]']:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click()
                        time.sleep(1)
                        fi = page.query_selector('input[type="file"]')
                        if fi:
                            fi.set_input_files(paths)
                            uploaded = True
                            break
        except Exception as e:
            logger.warning("Reference frames upload failed: %s", e)
            return False
        if not uploaded:
            logger.warning("Could not find file input for upload")
            return False
        logger.info("Uploaded %d reference frames: %s", len(paths), [Path(p).name for p in paths])
        time.sleep(3 + len(paths))
        return True

    def _fill_and_submit(self, page, prompt_text: str):
        inp = page.query_selector('[contenteditable="true"].tiptap')
        if not inp or not inp.is_visible():
            inp = page.query_selector('[contenteditable="true"]')
        if not inp:
            raise RuntimeError("Prompt input not found")
        inp.evaluate("el => { el.scrollIntoView({block:'center'}); el.focus(); }")
        time.sleep(0.3)
        page.keyboard.press("Control+a")
        time.sleep(0.1)
        page.keyboard.press("Backspace")
        time.sleep(0.3)
        page.keyboard.type(prompt_text, delay=8)
        time.sleep(0.5)
        logger.info("Typed prompt (%d chars): %s", len(prompt_text), prompt_text[:80])
        submit = page.query_selector('button[aria-label="Submit"]')
        if submit and submit.is_visible() and submit.is_enabled():
            submit.evaluate("el => el.click()")
            logger.info("Submitted")
        else:
            page.keyboard.press("Enter")
            logger.info("Submitted via Enter key")
        time.sleep(3)

    def _get_all_video_urls(self, page) -> set:
        try:
            urls = page.evaluate("""() => {
                const urls = new Set();
                document.querySelectorAll('video').forEach(v => {
                    const s = v.src || v.currentSrc || '';
                    if (s) urls.add(s);
                    v.querySelectorAll('source').forEach(src => {
                        const ss = src.src || '';
                        if (ss) urls.add(ss);
                    });
                });
                document.querySelectorAll('[src*=".mp4"]').forEach(el => {
                    urls.add(el.src || el.getAttribute('src'));
                });
                return [...urls].filter(u => u && !u.includes('thumbnail'));
            }""")
            return set(urls)
        except Exception:
            return set()

    def _wait_for_new_video(self, page, before_urls: set) -> Optional[str]:
        """Detect new video via network response interception + DOM fallback.

        Uses Playwright's response listener for instant detection the moment
        the browser receives a video response.
        """
        timeout = self.timeout
        logger.info("Waiting for new video (event-driven, timeout: %ds)...", timeout)

        detected_video = {"url": None}

        def _on_response(response):
            try:
                url = response.url
                if url in before_urls or url in self._known_video_urls:
                    return
                if "thumbnail" in url:
                    return
                ct = response.headers.get("content-type", "")
                is_video = (
                    "video" in ct
                    or url.endswith(".mp4")
                    or ".mp4?" in url
                    or "video" in url.split("?")[0].rsplit("/", 1)[-1]
                )
                if is_video and detected_video["url"] is None:
                    detected_video["url"] = url
                    logger.info("⚡ Video response intercepted: %s", url[:120])
            except Exception:
                pass

        page.on("response", _on_response)

        start = time.time()
        last_status_log = 0

        try:
            while True:
                elapsed = time.time() - start
                if elapsed >= timeout:
                    break

                if detected_video["url"]:
                    logger.info("Video detected via network in %.1fs", elapsed)
                    return detected_video["url"]

                try:
                    current_urls = self._get_all_video_urls(page)
                    new_urls = current_urls - before_urls - self._known_video_urls
                    if new_urls:
                        url = next(iter(new_urls))
                        logger.info("Video detected via DOM in %.1fs: %s", elapsed, url[:120])
                        return url
                except Exception:
                    pass

                if elapsed >= 9 and elapsed - last_status_log >= 9:
                    try:
                        body = page.inner_text("body")[:600]
                        if "Server failed" in body:
                            logger.error("Grok returned 'Server failed'")
                            return None
                    except Exception:
                        pass

                int_elapsed = int(elapsed)
                if int_elapsed > 0 and int_elapsed % 30 == 0 and int_elapsed != last_status_log:
                    logger.info("   ... waiting for video (%.0fs / %ds)", elapsed, timeout)
                    last_status_log = int_elapsed

                time.sleep(0.5)
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

        logger.error("Timed out after %ds", timeout)
        return None

    def _download_video(self, page, video_url: str, output_path: Path) -> bool:
        if video_url.startswith("http"):
            try:
                b64 = page.evaluate("""async (url) => {
                    try {
                        const r = await fetch(url, {credentials:'include'});
                        if (!r.ok) return {error: 'HTTP ' + r.status};
                        const buf = await r.arrayBuffer();
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        const chunk = 8192;
                        for (let i = 0; i < bytes.length; i += chunk) {
                            bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                        }
                        return {b64: btoa(bin), size: bytes.length};
                    } catch(e) { return {error: e.message}; }
                }""", video_url)
                if b64 and "b64" in b64:
                    video_bytes = base64.b64decode(b64["b64"])
                    output_path.write_bytes(video_bytes)
                    size_kb = len(video_bytes) / 1024
                    logger.info("Downloaded via JS: %s (%.1f KB)", output_path.name, size_kb)
                    if size_kb > 50:
                        return True
            except Exception as e:
                logger.warning("JS fetch error: %s", e)

        if video_url.startswith("http"):
            try:
                resp = page.request.get(video_url)
                if resp.ok:
                    data = resp.body()
                    ct = resp.headers.get("content-type", "")
                    if len(data) > 50_000 and ("video" in ct or "octet" in ct):
                        output_path.write_bytes(data)
                        logger.info("Downloaded via request: %s (%.1f KB)", output_path.name, len(data) / 1024)
                        return True
            except Exception as e:
                logger.warning("request.get failed: %s", e)

        if video_url.startswith("http"):
            try:
                cookies = page.context.cookies()
                cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                user_agent = page.evaluate("() => navigator.userAgent")
                subprocess.run(
                    ["curl", "-sL", "-o", str(output_path),
                     "-H", f"Cookie: {cookie_str}",
                     "-H", f"User-Agent: {user_agent}",
                     "-H", "Referer: https://grok.com/imagine",
                     video_url],
                    capture_output=True, timeout=120,
                )
                if output_path.exists() and output_path.stat().st_size > 50_000:
                    logger.info("Downloaded via curl: %s (%.1f KB)", output_path.name, output_path.stat().st_size / 1024)
                    return True
            except Exception as e:
                logger.warning("curl failed: %s", e)

        if video_url.startswith("blob:"):
            try:
                b64 = page.evaluate("""async (url) => {
                    const r = await fetch(url);
                    const buf = await r.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let bin = '';
                    for (let i = 0; i < bytes.length; i += 8192) {
                        bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
                    }
                    return btoa(bin);
                }""", video_url)
                if b64:
                    video_bytes = base64.b64decode(b64)
                    output_path.write_bytes(video_bytes)
                    return len(video_bytes) > 50_000
            except Exception as e:
                logger.warning("Blob download failed: %s", e)

        logger.error("All download methods failed for: %s", video_url[:120])
        return False

    def __enter__(self):
        self.start_browser()
        return self

    def __exit__(self, *args):
        self.stop_browser()
