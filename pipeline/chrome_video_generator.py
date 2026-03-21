"""
chrome_video_generator.py — Generate video clips via Grok using real Chrome browser.

Launches a real Google Chrome browser with CDP (Chrome DevTools Protocol)
and uses Playwright to automate Grok's /imagine page for AI video generation.
Persistent Chrome user-data-dir preserves login sessions across runs.
"""

import os
import re
import time
import json
import base64
import signal
import logging
import subprocess
from pathlib import Path
from typing import Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Chrome binary search paths
CHROME_PATHS = [
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
]

# Default CDP port for the Grok Chrome instance
GROK_CDP_PORT = 9222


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


class ChromeVideoGenerator:
    """Generate video clips through Grok's /imagine page using real Chrome + CDP."""

    def __init__(
        self,
        profile_name: str = "grok_default",
        headless: bool = True,
        grok_url: str = "https://grok.com",
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        cdp_host: str = "127.0.0.1",
        cdp_port: int = GROK_CDP_PORT,
        docker_chrome: bool = False,
    ):
        self.profile_name = profile_name
        self.headless = headless
        self.grok_url = grok_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.cdp_host = cdp_host
        self.cdp_port = cdp_port
        self.docker_chrome = docker_chrome

        from pipeline.config import PROJECT_ROOT
        self.project_root = PROJECT_ROOT
        self.data_dir = PROJECT_ROOT / "credentials" / "chrome_grok_profile" / profile_name
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        self._chrome_proc: Optional[subprocess.Popen] = None
        self._chrome_log = None
        self._playwright = None
        self._browser = None
        self._ctx = None
        self._page = None
        self._on_imagine = False
        self._known_video_urls: set = set()

    # ── Chrome binary discovery ──────────────────────────────────────

    @staticmethod
    def _find_chrome() -> Optional[str]:
        for p in CHROME_PATHS:
            if os.path.isfile(p):
                return p
        return None

    # ── Stale lock cleanup ───────────────────────────────────────────

    def _remove_stale_locks(self):
        """Remove stale Chrome lock files that prevent startup."""
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock = self.data_dir / name
            if lock.exists() or lock.is_symlink():
                try:
                    lock.unlink()
                except Exception:
                    pass

    # ── Kill existing CDP processes ──────────────────────────────────

    def _kill_existing_cdp(self):
        """Kill any process using our CDP port."""
        try:
            result = subprocess.run(
                ["lsof", "-ti", f":{self.cdp_port}"],
                capture_output=True, text=True, timeout=5,
            )
            for pid in result.stdout.strip().split("\n"):
                pid = pid.strip()
                if pid and pid.isdigit():
                    os.kill(int(pid), signal.SIGTERM)
            if result.stdout.strip():
                time.sleep(2)
        except Exception:
            pass

    # ── Launch Chrome subprocess ─────────────────────────────────────

    def _launch_chrome(self):
        """Launch a local Chrome process with CDP remote debugging."""
        chrome = self._find_chrome()
        if not chrome:
            raise RuntimeError(
                "Chrome not found — install google-chrome-stable:\n"
                "  wget -qO- https://dl.google.com/linux/linux_signing_key.pub | sudo gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg\n"
                '  echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] http://dl.google.com/linux/chrome/deb/ stable main" | sudo tee /etc/apt/sources.list.d/google-chrome.list\n'
                "  sudo apt update && sudo apt install -y google-chrome-stable"
            )

        self._kill_existing_cdp()
        self._remove_stale_locks()

        if not self.headless and not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        cmd = [
            chrome,
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-client-side-phishing-detection",
            "--disable-default-apps",
            "--disable-hang-monitor",
            "--disable-popup-blocking",
            "--disable-prompt-on-repost",
            "--disable-sync",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-setuid-sandbox",
            "--metrics-recording-only",
            "--safebrowsing-disable-auto-update",
            "--window-size=1920,1080",
            # ── Anti-detection flags ──
            "--disable-blink-features=AutomationControlled",
            "--disable-features=IsolateOrigins,site-per-process",
            "--disable-infobars",
            "--disable-automation",
            "--lang=en-US,en",
            '--user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        ]
        if self.headless:
            cmd.append("--headless=new")

        cmd.append("about:blank")

        logger.info("Launching Chrome on CDP port %d (headless=%s) ...", self.cdp_port, self.headless)
        log_path = self.project_root / "data" / "chrome_grok_stderr.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._chrome_log = open(log_path, "w")
        self._chrome_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=self._chrome_log,
        )

        # Wait for CDP to be ready
        import urllib.request
        for i in range(30):
            time.sleep(1)
            try:
                resp = urllib.request.urlopen(
                    f"http://{self.cdp_host}:{self.cdp_port}/json/version", timeout=2
                )
                if "webSocketDebuggerUrl" in resp.read().decode():
                    logger.info("Chrome CDP ready (took %ds)", i + 1)
                    return
            except Exception:
                pass
        raise RuntimeError(f"Chrome did not start on CDP port {self.cdp_port} within 30s")

    # ── Connect Playwright to CDP ────────────────────────────────────

    # ── Stealth fingerprint injection ─────────────────────────────────

    _STEALTH_JS = """
    // ── Hide webdriver flag ──
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    // Remove from prototype too
    delete Navigator.prototype.webdriver;

    // ── Fake plugins (Chrome normally has 5) ──
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const arr = [
                { name: 'Chrome PDF Plugin',       filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chrome PDF Viewer',       filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                { name: 'Native Client',           filename: 'internal-nacl-plugin', description: '' },
                { name: 'Chromium PDF Plugin',     filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                { name: 'Chromium PDF Viewer',     filename: 'internal-pdf-viewer', description: '' },
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(p => p.name === n);
            arr.refresh = () => {};
            return arr;
        }
    });

    // ── Fake mimeTypes ──
    Object.defineProperty(navigator, 'mimeTypes', {
        get: () => {
            const arr = [
                { type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format' },
                { type: 'application/x-google-chrome-pdf', suffixes: 'pdf', description: 'Portable Document Format' },
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(m => m.type === n);
            return arr;
        }
    });

    // ── Fake languages ──
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    Object.defineProperty(navigator, 'language',  { get: () => 'en-US' });

    // ── Fake platform ──
    Object.defineProperty(navigator, 'platform', { get: () => 'Linux x86_64' });

    // ── Fake hardwareConcurrency ──
    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });

    // ── Fake deviceMemory ──
    Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });

    // ── Fake maxTouchPoints ──
    Object.defineProperty(navigator, 'maxTouchPoints', { get: () => 0 });

    // ── Patch chrome.runtime to look like a real browser ──
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) window.chrome.runtime = { connect: () => {}, sendMessage: () => {} };

    // ── Patch permissions query ──
    const origQuery = Permissions.prototype.query;
    Permissions.prototype.query = function(params) {
        if (params.name === 'notifications') {
            return Promise.resolve({ state: Notification.permission });
        }
        return origQuery.call(this, params);
    };

    // ── Canvas fingerprint noise ──
    const _toDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function(type) {
        const ctx2d = this.getContext('2d');
        if (ctx2d) {
            const imgData = ctx2d.getImageData(0, 0, this.width, this.height);
            for (let i = 0; i < imgData.data.length; i += 4) {
                imgData.data[i]   ^= 1;   // tiny bit flip — invisible but unique
                imgData.data[i+1] ^= 1;
            }
            ctx2d.putImageData(imgData, 0, 0);
        }
        return _toDataURL.apply(this, arguments);
    };

    // ── WebGL vendor/renderer spoofing ──
    const _getParam = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(p) {
        if (p === 37445) return 'Google Inc. (NVIDIA)';
        if (p === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)';
        return _getParam.apply(this, arguments);
    };
    if (typeof WebGL2RenderingContext !== 'undefined') {
        const _getParam2 = WebGL2RenderingContext.prototype.getParameter;
        WebGL2RenderingContext.prototype.getParameter = function(p) {
            if (p === 37445) return 'Google Inc. (NVIDIA)';
            if (p === 37446) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1650 Direct3D11 vs_5_0 ps_5_0, D3D11)';
            return _getParam2.apply(this, arguments);
        };
    }

    // ── Prevent iframe contentWindow detection ──
    const _createElement = document.createElement.bind(document);
    // noop — just ensure no weird iframe probe overrides

    // ── Connection / network info ──
    if (navigator.connection) {
        Object.defineProperty(navigator.connection, 'rtt', { get: () => 50 });
        Object.defineProperty(navigator.connection, 'downlink', { get: () => 10 });
        Object.defineProperty(navigator.connection, 'effectiveType', { get: () => '4g' });
    }

    console.log('[stealth] fingerprint patches applied');
    """

    def _inject_stealth(self, page):
        """Inject anti-fingerprint stealth scripts into a page."""
        try:
            page.evaluate(self._STEALTH_JS)
            logger.debug("Stealth JS injected into page")
        except Exception as e:
            logger.warning("Stealth injection failed: %s", e)

    def _inject_stealth_on_all(self):
        """Inject stealth scripts on all existing pages and register for new ones."""
        if not self._ctx:
            return
        # Add init script so every new page/navigation gets stealth
        try:
            self._ctx.add_init_script(self._STEALTH_JS)
            logger.info("Stealth init script registered on context")
        except Exception as e:
            logger.warning("Could not register stealth init script: %s", e)
        # Inject into existing pages
        for p in self._ctx.pages:
            self._inject_stealth(p)

    def _connect_playwright(self):
        """Connect Playwright to the running Chrome CDP endpoint."""
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        cdp_url = f"http://{self.cdp_host}:{self.cdp_port}"
        self._browser = self._playwright.chromium.connect_over_cdp(cdp_url)

        if self._browser.contexts:
            self._ctx = self._browser.contexts[0]
        else:
            self._ctx = self._browser.new_context()

        # ── Inject stealth fingerprint patches ──
        self._inject_stealth_on_all()

        if self._ctx.pages:
            self._page = self._ctx.pages[0]
        else:
            self._page = self._ctx.new_page()

        self._on_imagine = False
        logger.info("Playwright connected to Chrome CDP (stealth enabled)")

    # ── Public browser lifecycle ─────────────────────────────────────

    def start_browser(self):
        """Start Chrome and connect Playwright."""
        if self._ctx is not None:
            return

        if self.docker_chrome:
            # Docker Chrome: just connect to existing CDP endpoint
            logger.info("Connecting to Docker Chrome at %s:%d ...", self.cdp_host, self.cdp_port)
            self._connect_playwright()
        else:
            # Local Chrome: launch process then connect
            self._launch_chrome()
            self._connect_playwright()

        logger.info("Chrome started, profile: %s", self.profile_name)

    def stop_browser(self):
        """Disconnect Playwright and stop Chrome."""
        try:
            if self._playwright:
                self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

        self._browser = None
        self._ctx = None
        self._page = None
        self._on_imagine = False

        if self._chrome_proc:
            try:
                self._chrome_proc.terminate()
                self._chrome_proc.wait(timeout=5)
            except Exception:
                try:
                    self._chrome_proc.kill()
                except Exception:
                    pass
            self._chrome_proc = None

        if self._chrome_log:
            try:
                self._chrome_log.close()
            except Exception:
                pass
            self._chrome_log = None

        logger.info("Browser stopped")

    def ensure_browser(self):
        """Ensure the browser is running; start if needed."""
        if self._ctx is None or self._page is None:
            self.start_browser()

    def get_auth_cookies(self) -> list[dict]:
        """Return Grok auth cookies from the active browser context."""
        self.ensure_browser()
        try:
            from pipeline.account_manager import AUTH_COOKIE_NAMES
            all_cookies = self._ctx.cookies([self.grok_url])
            return [c for c in all_cookies if c.get("name") in AUTH_COOKIE_NAMES]
        except Exception as e:
            logger.warning("Could not read auth cookies from context: %s", e)
            return []

    def apply_account_cookies(self, cookies: list[dict]) -> bool:
        """Apply stored account cookies to the active browser context."""
        if not cookies:
            return False
        self.ensure_browser()
        try:
            self._ctx.clear_cookies()
            self._ctx.add_cookies(cookies)
            self._on_imagine = False
            self._page.goto(self.grok_url, wait_until="domcontentloaded", timeout=45_000)
            time.sleep(1.5)
            logger.info("Applied %d account cookies", len(cookies))
            return True
        except Exception as e:
            logger.warning("Failed to apply account cookies: %s", e)
            return False

    # ── Authentication ───────────────────────────────────────────────

    def authenticate(self) -> bool:
        """Open Chrome for the user to log into Grok interactively."""
        chrome = self._find_chrome()
        if not chrome:
            logger.error("Chrome not found — install google-chrome-stable")
            return False

        print("\n🌐 Opening Chrome for Grok login ...")
        print("   1) Log in with your SuperGrok / X account")
        print("   2) Make sure you can generate videos on /imagine")
        print("   3) Close the browser window when done\n")

        self._kill_existing_cdp()
        self._remove_stale_locks()

        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        # Launch Chrome headed for interactive login
        auth_port = self.cdp_port + 100  # Use a different port to avoid conflicts
        cmd = [
            chrome,
            f"--remote-debugging-port={auth_port}",
            f"--user-data-dir={self.data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--window-size=1280,720",
            f"{self.grok_url}/imagine",
        ]

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Wait for the user to close Chrome
            proc.wait()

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

    def is_authenticated(self) -> bool:
        return (self.data_dir / "authenticated.json").exists()

    # ── Navigation ───────────────────────────────────────────────────

    def _ensure_on_imagine(self, page):
        """Navigate to /imagine if not already there."""
        if self._on_imagine:
            url = page.url
            if "/imagine" in url:
                return
        imagine_url = self.grok_url.rstrip("/") + "/imagine"
        logger.info("Navigating to %s", imagine_url)
        page.goto(imagine_url, wait_until="domcontentloaded", timeout=60_000)
        time.sleep(4)
        self._wait_for_cloudflare(page)
        self._dump_imagine_snapshot(page)
        self._dismiss_imagine_popups(page)
        try:
            page.wait_for_selector('[contenteditable="true"]', timeout=20_000)
        except Exception:
            logger.warning("Prompt input not found (URL: %s)", page.url)
        self._known_video_urls = self._get_all_video_urls(page)
        self._on_imagine = True

    # ── Clip generation ──────────────────────────────────────────────

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        reference_frame: Optional[str | Path] = None,
        reference_frames: Optional[list[str | Path]] = None,
        clip_duration: float = 7.0,
    ) -> GenerationResult:
        """Generate a single video clip via Grok /imagine."""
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

                if not self._select_video_mode(page):
                    return {
                        "success": False,
                        "error": "Could not switch Grok /imagine to Video mode (popup or UI mismatch)",
                    }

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
                return {
                    "success": False,
                    "error": f"All {self.max_retries} attempts failed: {e}",
                    "generation_time": time.time() - start_time,
                }
        return {"success": False, "error": "Exhausted retries"}

    # ── Cloudflare handling ──────────────────────────────────────────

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

    # ── Login detection ──────────────────────────────────────────────

    def _needs_login(self, page) -> bool:
        url = page.url.lower()
        if "/login" in url or "/signin" in url or "/auth/" in url:
            return True
        inp = page.query_selector('[contenteditable="true"].tiptap, .ProseMirror[contenteditable]')
        return inp is None

    # ── Video mode selection ─────────────────────────────────────────

    def _dump_imagine_snapshot(self, page):
        """Save a fresh /imagine HTML snapshot for selector debugging."""
        try:
            snapshot_dir = self.project_root / "data" / "debug_bootstrap"
            snapshot_dir.mkdir(parents=True, exist_ok=True)
            html = page.content()
            out = snapshot_dir / "grok_imagine_latest.html"
            out.write_text(html, encoding="utf-8")
            logger.info("Saved imagine HTML snapshot: %s", out)
        except Exception as e:
            logger.debug("Could not dump imagine snapshot: %s", e)

    def _dismiss_imagine_popups(self, page):
        """Best-effort dismiss of modals/overlays/popups that block input."""
        for _ in range(2):
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            time.sleep(0.15)

        close_selectors = [
            'button[aria-label="Close"]',
            'button[aria-label="Dismiss"]',
            'button:has-text("Close")',
            'button:has-text("Dismiss")',
            'button:has-text("Not now")',
            'button:has-text("Got it")',
            'button:has-text("Continue")',
            'button:has-text("Accept")',
            'button:has-text("Allow")',
            '[role="dialog"] button[aria-label="Close"]',
        ]
        for sel in close_selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    time.sleep(0.25)
            except Exception:
                continue

        # Handle known upgrade modal pattern observed on /imagine.
        try:
            dismissed = page.evaluate("""() => {
                const dialogs = Array.from(document.querySelectorAll('[role="dialog"], #dialog-portal *'));
                for (const root of dialogs) {
                    const text = (root.textContent || '').toLowerCase();
                    if (!text.includes('upgrade to supergrok')) continue;
                    const closeCandidates = root.querySelectorAll('button, [role="button"]');
                    for (const el of closeCandidates) {
                        const t = (el.textContent || '').trim().toLowerCase();
                        const a = (el.getAttribute('aria-label') || '').trim().toLowerCase();
                        if (a === 'close' || t === 'close' || t === 'dismiss' || t === 'not now' || t === 'maybe later' || t === 'skip' || t === 'no thanks' || t === 'x') {
                            el.click();
                            return true;
                        }
                    }
                    // Fallback: send click on top-right-ish icon button in dialog.
                    const iconBtn = Array.from(closeCandidates).find(el => {
                        const rect = el.getBoundingClientRect();
                        return rect.width <= 44 && rect.height <= 44;
                    });
                    if (iconBtn) {
                        iconBtn.click();
                        return true;
                    }
                }
                return false;
            }""")
            if dismissed:
                time.sleep(0.35)
        except Exception:
            pass

        try:
            page.evaluate("""() => {
                const candidates = document.querySelectorAll(
                    '[role="dialog"], [aria-modal="true"], [data-state="open"], [class*="overlay" i], [class*="backdrop" i], [id*="cookie" i], [class*="cookie" i]'
                );
                for (const el of candidates) {
                    const txt = (el.textContent || '').toLowerCase();
                    const blocky = txt.includes('cookie') || txt.includes('consent') || txt.includes('welcome') || txt.includes('announcement') || txt.includes('upgrade') || el.getAttribute('role') === 'dialog';
                    if (!blocky) continue;
                    el.style.pointerEvents = 'none';
                    el.style.display = 'none';
                    el.setAttribute('aria-hidden', 'true');
                }
                document.querySelectorAll('body, html').forEach(el => {
                    el.style.overflow = 'auto';
                });
            }""")
        except Exception:
            pass

    def _is_video_mode_active(self, page) -> bool:
        """Return True if Video mode is active in Grok /imagine."""
        try:
            return bool(page.evaluate("""() => {
                const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                const group = document.querySelector('[role="radiogroup"][aria-label="Generation mode"]');
                if (!group) return false;
                const radios = Array.from(group.querySelectorAll('[role="radio"]'));
                const videoRadio = radios.find(el => norm(el.textContent).includes('video'));
                if (!videoRadio) return false;
                return (videoRadio.getAttribute('aria-checked') || '').toLowerCase() === 'true';
            }"""))
        except Exception:
            return False

    def _select_video_mode(self, page) -> bool:
        """Ensure Grok /imagine is set to Video mode, not Image."""
        try:
            self._dismiss_imagine_popups(page)

            if self._is_video_mode_active(page):
                logger.info("Video mode already active")
                return True

            # Strategy 0: exact Generation mode radiogroup from live /imagine snapshot.
            try:
                clicked = page.evaluate("""() => {
                    const group = document.querySelector('[role="radiogroup"][aria-label="Generation mode"]');
                    if (!group) return false;
                    const radios = Array.from(group.querySelectorAll('[role="radio"]'));
                    const video = radios.find(el => (el.textContent || '').toLowerCase().includes('video'));
                    if (!video) return false;
                    video.click();
                    return true;
                }""")
                if clicked:
                    time.sleep(0.6)
                    if self._is_video_mode_active(page):
                        logger.info("Selected Video mode via Generation mode radiogroup")
                        return True
            except Exception:
                pass

            for sel in [
                'button:has-text("Video")',
                'button >> text="Video"',
                '[role="button"]:has-text("Video")',
                '[role="radio"]:has-text("Video")',
            ]:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click()
                        time.sleep(0.8)
                        if self._is_video_mode_active(page):
                            logger.info("Clicked 'Video' toggle button")
                            return True
                except Exception:
                    continue

            clicked = page.evaluate("""
                () => {
                    const buttons = document.querySelectorAll('button, [role="button"]');
                    for (const el of buttons) {
                        const txt = (el.textContent || '').trim();
                        if (txt === 'Video') {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            if clicked:
                time.sleep(0.8)
                if self._is_video_mode_active(page):
                    logger.info("Selected Video mode via JS")
                    return True

            btn = page.query_selector('button[aria-label="Model select"]')
            if btn and btn.is_visible():
                text = (btn.inner_text() or "").strip().lower()
                if "video" in text:
                    logger.info("Already in Video mode (dropdown)")
                    return True
                btn.click()
                time.sleep(1.5)
                for sel in [
                    '[data-radix-collection-item]:has-text("Video")',
                    '[role="menuitem"]:has-text("Video")',
                    '[role="option"]:has-text("Video")',
                ]:
                    try:
                        opt = page.query_selector(sel)
                        if opt and opt.is_visible():
                            opt.click()
                            time.sleep(0.8)
                            if self._is_video_mode_active(page):
                                logger.info("Selected Video mode via dropdown")
                                return True
                    except Exception:
                        continue
                page.keyboard.press("Escape")
                time.sleep(0.5)

            logger.warning("Could not confirm Video mode; generation may default to Image")
            return False
        except Exception as e:
            logger.warning("select_video_mode error: %s", e)
            return False

    # ── Reference frame upload ───────────────────────────────────────

    def _upload_reference_frames(self, page, frame_paths: list) -> bool:
        valid_paths = [str(Path(fp)) for fp in frame_paths if Path(fp).exists()]
        # Grok continuity should use only one image: the most recent frame.
        paths = valid_paths[-1:] if valid_paths else []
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

    # ── Prompt fill & submit ─────────────────────────────────────────

    def _fill_and_submit(self, page, prompt_text: str):
        self._dismiss_imagine_popups(page)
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
        self._dismiss_imagine_popups(page)
        submit = page.query_selector('button[aria-label="Submit"]')
        if submit and submit.is_visible() and submit.is_enabled():
            submit.evaluate("el => el.click()")
            logger.info("Submitted")
        else:
            page.keyboard.press("Enter")
            logger.info("Submitted via Enter key")
        time.sleep(3)

    # ── Video URL detection ──────────────────────────────────────────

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

    def _check_and_click_make_video(self, page) -> bool:
        """Check if a 'Make video' button appeared and click it.

        On Grok /imagine the 'Make video' button has aria-label='Make video'
        but empty text content. It appears after prompt submission.
        """
        try:
            # ── Primary: aria-label selector (confirmed from scrape) ──
            btn = page.query_selector('button[aria-label="Make video"]')
            if btn and btn.is_visible():
                btn.click()
                logger.info("Clicked 'Make video' button (aria-label)")
                time.sleep(3)
                return True

            # ── Fallback: text content ──
            for sel in [
                'button:has-text("Make video")',
                'button:has-text("make video")',
                'button:has-text("Generate video")',
                'button:has-text("Create video")',
            ]:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        btn.click()
                        logger.info("Clicked '%s' button", btn.inner_text().strip() or sel)
                        time.sleep(3)
                        return True
                except Exception:
                    continue

            # ── JS fallback: scan aria-label and text ──
            clicked = page.evaluate("""
                () => {
                    const buttons = document.querySelectorAll('button, [role="button"]');
                    for (const el of buttons) {
                        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                        const txt = (el.textContent || '').trim().toLowerCase();
                        if (aria.includes('make video') || txt.includes('make video') ||
                            aria.includes('generate video') || txt.includes('generate video')) {
                            el.click();
                            return aria || txt || 'unknown';
                        }
                    }
                    return null;
                }
            """)
            if clicked:
                logger.info("Clicked 'Make video' via JS scan: %s", clicked)
                time.sleep(3)
                return True
        except Exception as e:
            logger.debug("make_video check error: %s", e)
        return False

    def _wait_for_new_video(self, page, before_urls: set) -> Optional[str]:
        """Detect new video via network response interception + DOM fallback.

        Uses Playwright's response listener for instant detection the moment
        the browser receives a video response, instead of polling on a fixed
        interval.
        """
        timeout = self.timeout
        logger.info("Waiting for new video (event-driven, timeout: %ds)...", timeout)

        # Event-driven: capture video URL from network responses instantly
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

        make_video_clicked = False
        start = time.time()
        last_status_log = 0

        try:
            while True:
                elapsed = time.time() - start
                if elapsed >= timeout:
                    break

                # Instant return if network listener caught a video
                if detected_video["url"]:
                    logger.info("Video detected via network in %.1fs", elapsed)
                    return detected_video["url"]

                # DOM fallback check (catches blob: URLs and pre-set src attrs)
                try:
                    current_urls = self._get_all_video_urls(page)
                    new_urls = current_urls - before_urls - self._known_video_urls
                    if new_urls:
                        url = next(iter(new_urls))
                        logger.info("Video detected via DOM in %.1fs: %s", elapsed, url[:120])
                        return url
                except Exception:
                    pass

                # Click "Make video" button if it appears
                if not make_video_clicked:
                    try:
                        if self._check_and_click_make_video(page):
                            make_video_clicked = True
                            before_urls = self._get_all_video_urls(page)
                    except Exception:
                        pass

                # Check for server errors periodically
                if elapsed >= 9 and elapsed - last_status_log >= 9:
                    try:
                        body = page.inner_text("body")[:600]
                        if "Server failed" in body:
                            logger.error("Grok returned 'Server failed'")
                            return None
                    except Exception:
                        pass

                # Progress log every 30s
                int_elapsed = int(elapsed)
                if int_elapsed > 0 and int_elapsed % 30 == 0 and int_elapsed != last_status_log:
                    logger.info("   ... waiting for video (%.0fs / %ds)", elapsed, timeout)
                    last_status_log = int_elapsed

                # Short sleep — detection is event-driven, this just drives the
                # fallback DOM check and button clicks
                time.sleep(0.5)
        finally:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass

        logger.error("Timed out after %ds", timeout)
        return None

    # ── Video download ───────────────────────────────────────────────

    def _download_video(self, page, video_url: str, output_path: Path) -> bool:
        # Method 1: JS fetch inside browser context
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

        # Method 2: Playwright request API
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

        # Method 3: curl with browser cookies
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

        # Method 4: blob URL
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

    # ── Context manager support ──────────────────────────────────────

    def __enter__(self):
        self.start_browser()
        return self

    def __exit__(self, *args):
        self.stop_browser()
