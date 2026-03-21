"""
arena_video_generator.py - Generate video clips via Arena.ai using real Chrome browser.

Launches a real Google Chrome browser with CDP (Chrome DevTools Protocol)
and uses Playwright to automate Arena.ai's /video page for AI video generation.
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

# Default CDP port for the Arena Chrome instance
ARENA_CDP_PORT = 9222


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


class ArenaVideoGenerator:
    """Generate video clips through Arena.ai's /video page using real Chrome + CDP."""

    def __init__(
        self,
        profile_name: str = "arena_default",
        headless: bool = True,
        arena_url: str = "https://arena.ai",
        timeout: int = 300,
        max_retries: int = 3,
        download_dir: str = "",
        cdp_host: str = "127.0.0.1",
        cdp_port: int = ARENA_CDP_PORT,
        docker_chrome: bool = False,
    ):
        self.profile_name = profile_name
        self.headless = headless
        self.arena_url = arena_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.cdp_host = cdp_host
        self.cdp_port = cdp_port
        self.docker_chrome = docker_chrome

        from pipeline.config import PROJECT_ROOT
        self.project_root = PROJECT_ROOT
        self.data_dir = PROJECT_ROOT / "credentials" / "chrome_arena_profile" / profile_name
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        self._chrome_proc: Optional[subprocess.Popen] = None
        self._chrome_log = None
        self._playwright = None
        self._browser = None
        self._ctx = None
        self._page = None
        self._on_video_page = False
        self._known_video_urls: set = set()

    # -- Chrome binary discovery --

    @staticmethod
    def _find_chrome() -> Optional[str]:
        for p in CHROME_PATHS:
            if os.path.isfile(p):
                return p
        return None

    # -- Stale lock cleanup --

    def _remove_stale_locks(self):
        """Remove stale Chrome lock files that prevent startup."""
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock = self.data_dir / name
            if lock.exists() or lock.is_symlink():
                try:
                    lock.unlink()
                except Exception:
                    pass

    # -- Kill existing CDP processes --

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

    # -- Launch Chrome subprocess --

    def _launch_chrome(self):
        """Launch a local Chrome process with CDP remote debugging."""
        chrome = self._find_chrome()
        if not chrome:
            raise RuntimeError(
                "Chrome not found - install google-chrome-stable:\n"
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
            # -- Anti-detection flags --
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
        log_path = self.project_root / "data" / "chrome_arena_stderr.log"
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

    # -- Stealth fingerprint injection --

    _STEALTH_JS = """
    // -- Hide webdriver flag --
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
    delete Navigator.prototype.webdriver;

    // -- Fake plugins (Chrome normally has 5) --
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

    // -- Fake mimeTypes --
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

    // -- Fake languages --
    Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
    Object.defineProperty(navigator, 'language',  { get: () => 'en-US' });

    // -- Fake platform --
    Object.defineProperty(navigator, 'platform', { get: () => 'Linux x86_64' });

    // -- Fake hardwareConcurrency --
    Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });

    // -- Fake deviceMemory --
    Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });

    // -- Fake maxTouchPoints --
    Object.defineProperty(navigator, 'maxTouchPoints', { get: () => 0 });

    // -- Patch chrome.runtime to look like a real browser --
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) window.chrome.runtime = { connect: () => {}, sendMessage: () => {} };

    // -- Patch permissions query --
    const origQuery = Permissions.prototype.query;
    Permissions.prototype.query = function(params) {
        if (params.name === 'notifications') {
            return Promise.resolve({ state: Notification.permission });
        }
        return origQuery.call(this, params);
    };

    // -- Canvas fingerprint noise --
    const _toDataURL = HTMLCanvasElement.prototype.toDataURL;
    HTMLCanvasElement.prototype.toDataURL = function(type) {
        const ctx2d = this.getContext('2d');
        if (ctx2d) {
            const imgData = ctx2d.getImageData(0, 0, this.width, this.height);
            for (let i = 0; i < imgData.data.length; i += 4) {
                imgData.data[i]   ^= 1;
                imgData.data[i+1] ^= 1;
            }
            ctx2d.putImageData(imgData, 0, 0);
        }
        return _toDataURL.apply(this, arguments);
    };

    // -- WebGL vendor/renderer spoofing --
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

    // -- Connection / network info --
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
        try:
            self._ctx.add_init_script(self._STEALTH_JS)
            logger.info("Stealth init script registered on context")
        except Exception as e:
            logger.warning("Could not register stealth init script: %s", e)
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

        self._inject_stealth_on_all()

        if self._ctx.pages:
            self._page = self._ctx.pages[0]
        else:
            self._page = self._ctx.new_page()

        self._on_video_page = False
        logger.info("Playwright connected to Chrome CDP (stealth enabled)")

    # -- Public browser lifecycle --

    def start_browser(self):
        """Start Chrome and connect Playwright."""
        if self._ctx is not None:
            return

        if self.docker_chrome:
            logger.info("Connecting to Docker Chrome at %s:%d ...", self.cdp_host, self.cdp_port)
            self._connect_playwright()
        else:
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
        self._on_video_page = False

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

    # -- Debug Helpers --

    def _save_debug_page(self, page, prefix: str = "debug"):
        """Save page HTML and screenshot for debugging."""
        try:
            debug_dir = self.project_root / "data" / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            timestamp = time.strftime("%Y%m%d_%H%M%S")

            # Save HTML
            html_path = debug_dir / f"{prefix}_{timestamp}.html"
            html_content = page.content()
            html_path.write_text(html_content)
            logger.info("Saved debug HTML: %s", html_path)

            # Save screenshot
            screenshot_path = debug_dir / f"{prefix}_{timestamp}.png"
            page.screenshot(path=str(screenshot_path))
            logger.info("Saved debug screenshot: %s", screenshot_path)

            # Log page info
            logger.info("Debug - URL: %s", page.url)

            # Log visible buttons
            buttons = page.evaluate("""
                () => {
                    const btns = [];
                    document.querySelectorAll('button, [role="button"]').forEach(b => {
                        if (b.offsetParent !== null) {
                            btns.push({
                                text: (b.textContent || '').trim().substring(0, 50),
                                class: b.className,
                                id: b.id
                            });
                        }
                    });
                    return btns.slice(0, 20);
                }
            """)
            logger.info("Debug - Visible buttons: %s", buttons)

            # Log visible inputs
            inputs = page.evaluate("""
                () => {
                    const inps = [];
                    document.querySelectorAll('input, textarea, [contenteditable="true"]').forEach(i => {
                        if (i.offsetParent !== null) {
                            inps.push({
                                type: i.type || i.tagName,
                                placeholder: i.placeholder || '',
                                id: i.id
                            });
                        }
                    });
                    return inps.slice(0, 10);
                }
            """)
            logger.info("Debug - Visible inputs: %s", inputs)

            return html_path
        except Exception as e:
            logger.warning("Failed to save debug page: %s", e)
            return None

    def ensure_browser(self):
        """Ensure the browser is running and connected; start if needed."""
        if self._ctx is None or self._page is None:
            self.start_browser()
            return

        # Verify the browser connection is still alive
        try:
            # Simple check to see if page is responding
            _ = self._page.url
        except Exception as e:
            logger.warning("Browser connection lost (%s), attempting reconnection...", e)
            try:
                self._reconnect_browser()
            except Exception as reconnect_error:
                logger.error("Reconnection failed, restarting browser: %s", reconnect_error)
                self.stop_browser()
                time.sleep(2)
                self.start_browser()

    def get_auth_cookies(self) -> list[dict]:
        """Return Arena auth cookies from the active browser context."""
        self.ensure_browser()
        try:
            from pipeline.arena_account_manager import ARENA_AUTH_COOKIE_NAMES
            all_cookies = self._ctx.cookies([self.arena_url])
            return [c for c in all_cookies if c.get("name") in ARENA_AUTH_COOKIE_NAMES]
        except Exception as e:
            logger.warning("Could not read auth cookies from context: %s", e)
            return []

    def apply_account_cookies(self, cookies: list[dict]) -> bool:
        """Apply stored account cookies to the active browser context."""
        if not cookies:
            logger.warning("No cookies provided to apply")
            return False

        self.ensure_browser()
        logger.info("Applying %d account cookies...", len(cookies))

        try:
            # Step 1: First navigate to the domain to set cookies correctly
            logger.info("Step 1: Navigating to %s to set domain...", self.arena_url)
            self._page.goto(self.arena_url, wait_until="domcontentloaded", timeout=60_000)
            time.sleep(2)

            # Step 2: Wait for Cloudflare if present
            self._wait_for_cloudflare(self._page)

            # Step 3: Accept cookie consent if present (BEFORE applying auth cookies)
            self._accept_cookies(self._page)
            time.sleep(1)

            # Step 4: Clear existing cookies and add new ones
            logger.info("Step 2: Clearing existing cookies and applying new ones...")
            self._ctx.clear_cookies()
            time.sleep(0.5)

            # Add the auth cookies
            self._ctx.add_cookies(cookies)
            logger.info("Added %d cookies to context", len(cookies))

            # Step 5: Refresh the page to apply cookies
            logger.info("Step 3: Refreshing page to apply cookies...")
            self._page.reload(wait_until="domcontentloaded", timeout=60_000)
            time.sleep(4)

            # Step 6: Wait for Cloudflare again if it appears
            self._wait_for_cloudflare(self._page)

            # Step 7: Accept cookie consent again if it reappears
            self._accept_cookies(self._page)
            time.sleep(1)

            # Step 8: Check if we're logged in
            if self._is_logged_in(self._page):
                logger.info("Successfully applied cookies - user is logged in")
                self._on_video_page = False
                return True
            else:
                logger.warning("Cookies applied but user does not appear to be logged in")
                # Save debug info
                self._save_debug_page(self._page, "cookie_apply_failed")
                return False

        except Exception as e:
            logger.error("Failed to apply account cookies: %s", e)
            self._save_debug_page(self._page, "cookie_apply_error")
            return False

    def _is_logged_in(self, page) -> bool:
        """Check if user appears to be logged in on Arena.ai."""
        try:
            # Check for user avatar/profile indicators
            logged_in_indicators = [
                'img[alt*="profile" i]',
                'img[alt*="avatar" i]',
                '[data-testid*="user" i]',
                '[data-testid*="avatar" i]',
                'button[aria-label*="account" i]',
                'button[aria-label*="profile" i]',
                '.user-avatar',
                '.profile-avatar',
            ]

            for sel in logged_in_indicators:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        logger.info("Found logged-in indicator: %s", sel)
                        return True
                except Exception:
                    continue

            # Check if Login button is NOT prominently displayed
            login_btn = page.query_selector('button:has-text("Login"), a:has-text("Login"), button:has-text("Sign in")')
            if login_btn and login_btn.is_visible():
                logger.debug("Login button visible - likely not logged in")
                return False

            # Check URL - if we're on video page with textarea, likely logged in
            url = page.url.lower()
            if "/video" in url:
                inp = page.query_selector('textarea, [contenteditable="true"]')
                if inp and inp.is_visible():
                    logger.info("On video page with input visible - assuming logged in")
                    return True

            # Default to checking if there's no obvious login requirement
            body = (page.inner_text("body") or "")[:2000].lower()
            if "sign in" in body or "log in" in body or "create account" in body:
                return False

            return True  # Assume logged in if no clear sign of not being logged in

        except Exception as e:
            logger.warning("Error checking login state: %s", e)
            return False

    # -- Authentication --

    def authenticate(self) -> bool:
        """Open Chrome for the user to log into Arena.ai interactively."""
        chrome = self._find_chrome()
        if not chrome:
            logger.error("Chrome not found - install google-chrome-stable")
            return False

        print("\n[Browser] Opening Chrome for Arena.ai login ...")
        print("   1) Log in with your Arena.ai account")
        print("   2) Make sure you can access the /video page")
        print("   3) Close the browser window when done\n")

        self._kill_existing_cdp()
        self._remove_stale_locks()

        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        auth_port = self.cdp_port + 100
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
            f"{self.arena_url}/video",
        ]

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            proc.wait()

            marker = self.data_dir / "authenticated.json"
            marker.write_text(json.dumps({
                "profile": self.profile_name,
                "authenticated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }, indent=2))
            print("[OK] Authentication saved.")
            return True
        except Exception as e:
            logger.error("Auth failed: %s", e)
            return False

    def is_authenticated(self) -> bool:
        return (self.data_dir / "authenticated.json").exists()

    # -- Navigation --

    def _ensure_on_video_page(self, page, max_retries=3):
        """Navigate to /video with retry logic and robust error handling."""
        if self._on_video_page:
            try:
                url = page.url
                if "/video" in url:
                    return
            except Exception:
                # Page might be closed, need to reconnect
                pass

        video_url = self.arena_url.rstrip("/") + "/video"

        for attempt in range(max_retries):
            try:
                logger.info("Navigating to %s (attempt %d/%d)", video_url, attempt + 1, max_retries)

                # Check if page is still valid
                try:
                    _ = page.url
                except Exception:
                    logger.warning("Page disconnected, attempting to reconnect...")
                    self._reconnect_browser()
                    page = self._page

                # Navigate with increased timeout
                page.goto(video_url, wait_until="domcontentloaded", timeout=90_000)

                # Longer wait for page to stabilize
                time.sleep(6)

                # Wait for Cloudflare challenge if present
                cf_resolved = self._wait_for_cloudflare(page)
                if not cf_resolved:
                    logger.warning("Cloudflare challenge not resolved on attempt %d", attempt + 1)
                    if attempt < max_retries - 1:
                        time.sleep(5)
                        continue

                # Accept cookie consent if present
                self._accept_cookies(page)

                # Wait for the prompt textarea to appear
                try:
                    page.wait_for_selector('textarea, [contenteditable="true"]', timeout=30_000)
                except Exception as e:
                    logger.warning("Prompt input not found (URL: %s): %s", page.url, e)
                    # Check if we're on a login page instead
                    if self._needs_login(page):
                        logger.error("Redirected to login page - authentication required")
                        raise RuntimeError("Not logged in - run: python main.py --auth")

                self._known_video_urls = self._get_all_video_urls(page)
                self._on_video_page = True
                logger.info("Successfully loaded video page")
                return

            except Exception as e:
                logger.error("Navigation attempt %d failed: %s", attempt + 1, e)
                if attempt < max_retries - 1:
                    # Try to recover
                    time.sleep(5)
                    try:
                        self._reconnect_browser()
                        page = self._page
                    except Exception as reconnect_error:
                        logger.error("Reconnect failed: %s", reconnect_error)
                else:
                    raise RuntimeError(f"Failed to navigate to video page after {max_retries} attempts: {e}")

    def _reconnect_browser(self):
        """Attempt to reconnect to the browser if connection was lost."""
        logger.info("Attempting browser reconnection...")
        try:
            # First try to reconnect Playwright to existing Chrome
            if self._playwright:
                try:
                    self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None

            self._browser = None
            self._ctx = None
            self._page = None
            self._on_video_page = False

            # Try to reconnect if Chrome is still running
            if self._chrome_proc and self._chrome_proc.poll() is None:
                # Chrome is still running, just reconnect Playwright
                self._connect_playwright()
                logger.info("Successfully reconnected to existing Chrome process")
                return

            # Chrome died, need to restart everything
            logger.warning("Chrome process died, restarting...")
            self.stop_browser()
            time.sleep(2)
            self.start_browser()
            logger.info("Browser restarted successfully")

        except Exception as e:
            logger.error("Browser reconnection failed: %s", e)
            raise

    # -- Clip generation --

    def generate_clip(
        self,
        prompt_text: str,
        output_path: str | Path,
        reference_frame: Optional[str | Path] = None,
        reference_frames: Optional[list[str | Path]] = None,
        clip_duration: float = 7.0,
    ) -> GenerationResult:
        """Generate a single video clip via Arena.ai /video."""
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
                self._on_video_page = False
                self._ensure_on_video_page(page)

                if self._needs_login(page):
                    return {"success": False, "error": "Not logged in - run: python main.py --auth"}

                # Disable battle mode if enabled (we want direct model selection)
                self._disable_battle_mode(page)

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
                        self._on_video_page = False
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
                logger.info("[OK] Clip generated: %s (%.1fs)", output_path.name, gen_time)
                return {
                    "success": True,
                    "video_path": str(output_path),
                    "generation_time": gen_time,
                    "summary": f"Generated {clip_duration}s clip",
                }
            except Exception as e:
                logger.error("Attempt %d failed: %s", attempt + 1, e)
                if attempt < self.max_retries - 1:
                    self._on_video_page = False
                    time.sleep(5)
                    continue
                return {
                    "success": False,
                    "error": f"All {self.max_retries} attempts failed: {e}",
                    "generation_time": time.time() - start_time,
                }
        return {"success": False, "error": "Exhausted retries"}

    # -- Cloudflare handling --

    def _wait_for_cloudflare(self, page, timeout=90):
        """Wait for Cloudflare challenge to resolve with improved detection."""
        cf_patterns = [
            "challenge",
            "cloudflare",
            "turnstile",
            "please wait",
            "checking your browser",
            "ray id",
            "just a moment",
            "verify you are human",
            "ddos protection",
        ]

        try:
            body = (page.inner_text("body") or "")[:1500].lower()
        except Exception:
            body = ""

        # Check if Cloudflare challenge is present
        has_cf = any(pattern in body for pattern in cf_patterns)
        if not has_cf:
            return True

        logger.info("Cloudflare challenge detected, waiting up to %ds...", timeout)
        last_log_time = time.time()

        for elapsed in range(timeout):
            time.sleep(1)
            try:
                b = (page.inner_text("body") or "")[:1500].lower()
                if not any(pattern in b for pattern in cf_patterns):
                    logger.info("Cloudflare resolved after %ds", elapsed + 1)
                    # Extra wait for page to stabilize after CF challenge
                    time.sleep(3)
                    return True

                # Log progress every 15 seconds
                if time.time() - last_log_time >= 15:
                    logger.info("   Still waiting for Cloudflare... (%ds elapsed)", elapsed + 1)
                    last_log_time = time.time()
            except Exception as e:
                logger.debug("Cloudflare check error: %s", e)
                continue

        logger.warning("Cloudflare challenge did not resolve within %ds", timeout)
        return False

    # -- Cookie consent handling --

    def _accept_cookies(self, page) -> bool:
        """Click 'Accept Cookies' button if present on Arena.ai."""
        cookie_selectors = [
            'button:has-text("Accept Cookies")',
            'button:has-text("Accept All")',
            'button:has-text("Accept all cookies")',
            'button:has-text("I Accept")',
            'button:has-text("Got it")',
            'button:has-text("OK")',
            '[data-testid="cookie-accept"]',
            '.cookie-consent button',
            '#cookie-consent button',
        ]

        for sel in cookie_selectors:
            try:
                btn = page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    logger.info("Clicked cookie consent button: %s", sel)
                    time.sleep(1.5)
                    return True
            except Exception:
                continue

        # Also try JavaScript-based click for stubborn popups
        try:
            result = page.evaluate("""
                () => {
                    const buttons = document.querySelectorAll('button');
                    for (const btn of buttons) {
                        const text = (btn.textContent || '').trim().toLowerCase();
                        if (text.includes('accept') && (text.includes('cookie') || text.includes('all'))) {
                            btn.click();
                            return text;
                        }
                    }
                    // Also check for links that might be styled as buttons
                    const links = document.querySelectorAll('a');
                    for (const link of links) {
                        const text = (link.textContent || '').trim().toLowerCase();
                        if (text.includes('accept') && text.includes('cookie')) {
                            link.click();
                            return text;
                        }
                    }
                    return null;
                }
            """)
            if result:
                logger.info("Clicked cookie consent via JS: %s", result)
                time.sleep(1.5)
                return True
        except Exception as e:
            logger.debug("Cookie consent JS click failed: %s", e)

        logger.debug("No cookie consent banner found or already dismissed")
        return False

    # -- Login detection --

    def _needs_login(self, page) -> bool:
        url = page.url.lower()
        if "/login" in url or "/signin" in url or "/auth/" in url:
            return True
        # Check if the Login button is prominently visible
        try:
            login_btn = page.query_selector('button:has-text("Login"), a:has-text("Login")')
            if login_btn and login_btn.is_visible():
                # Check if there's a prompt input - if so, we might be in guest mode
                inp = page.query_selector('textarea, [contenteditable="true"]')
                if not inp or not inp.is_visible():
                    return True
        except Exception:
            pass
        return False

    # -- Battle mode handling --

    def _disable_battle_mode(self, page):
        """Disable battle mode to get direct video generation."""
        try:
            # Look for Battle Mode toggle and disable it
            for sel in [
                'button:has-text("Battle Mode")',
                '[aria-label*="Battle"]',
                'button[data-state="on"]:has-text("Battle")',
            ]:
                try:
                    btn = page.query_selector(sel)
                    if btn and btn.is_visible():
                        # Check if it's currently enabled
                        state = btn.get_attribute("data-state") or ""
                        aria_pressed = btn.get_attribute("aria-pressed") or ""
                        if state == "on" or aria_pressed == "true":
                            btn.click()
                            time.sleep(1)
                            logger.info("Disabled Battle Mode")
                            return
                except Exception:
                    continue
        except Exception as e:
            logger.debug("Battle mode check: %s", e)

    # -- Reference frame upload --

    def _upload_reference_frames(self, page, frame_paths: list) -> bool:
        valid_paths = [str(Path(fp)) for fp in frame_paths if Path(fp).exists()]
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
                for sel in [
                    'button:has-text("Add files")',
                    'button[aria-label="Attach"]',
                    'button[aria-label="Upload"]',
                    '[aria-label*="file"]',
                ]:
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

    # -- Prompt fill & submit --

    def _fill_and_submit(self, page, prompt_text: str):
        # Arena.ai uses a textarea for prompt input
        inp = page.query_selector('textarea')
        if not inp or not inp.is_visible():
            inp = page.query_selector('[contenteditable="true"]')
        if not inp:
            raise RuntimeError("Prompt input not found")

        inp.evaluate("el => { el.scrollIntoView({block:'center'}); el.focus(); }")
        time.sleep(0.3)

        # Clear existing content
        page.keyboard.press("Control+a")
        time.sleep(0.1)
        page.keyboard.press("Backspace")
        time.sleep(0.3)

        # Type the prompt
        inp.fill(prompt_text)
        time.sleep(0.5)
        logger.info("Typed prompt (%d chars): %s", len(prompt_text), prompt_text[:80])

        # Find and click submit button
        submit = None
        for sel in [
            'button[type="submit"]',
            'button[aria-label="Submit"]',
            'button[aria-label="Send"]',
            'button:has-text("Generate")',
            'button:has-text("Send")',
        ]:
            submit = page.query_selector(sel)
            if submit and submit.is_visible() and submit.is_enabled():
                break
            submit = None

        if submit:
            submit.evaluate("el => el.click()")
            logger.info("Submitted via button")
        else:
            # Try keyboard shortcut
            page.keyboard.press("Control+Enter")
            logger.info("Submitted via Ctrl+Enter")
        time.sleep(3)

    # -- Video URL detection --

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
        """Detect new video via network response interception + DOM fallback."""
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
                    logger.info("[Video] Response intercepted: %s", url[:120])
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

                # DOM fallback check
                try:
                    current_urls = self._get_all_video_urls(page)
                    new_urls = current_urls - before_urls - self._known_video_urls
                    if new_urls:
                        url = next(iter(new_urls))
                        logger.info("Video detected via DOM in %.1fs: %s", elapsed, url[:120])
                        return url
                except Exception:
                    pass

                # Check for server errors periodically
                if elapsed >= 9 and elapsed - last_status_log >= 9:
                    try:
                        body = page.inner_text("body")[:600]
                        if "Server failed" in body or "error" in body.lower():
                            logger.error("Arena returned an error")
                            return None
                    except Exception:
                        pass

                # Progress log every 30s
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

    # -- Video download --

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
                     "-H", f"Referer: {self.arena_url}/video",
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

    # -- Context manager support --

    def __enter__(self):
        self.start_browser()
        return self

    def __exit__(self, *args):
        self.stop_browser()
