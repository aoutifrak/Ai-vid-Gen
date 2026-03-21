"""
arena_scraper_tool.py - Robust Arena.ai scraper with state machine and debug snapshots.

This is a standalone scraper designed with:
- State machine for page tracking
- Comprehensive debug output on any error
- Fallback selectors for every element
- Explicit waits with verification
- Clean separation of concerns
"""

import os
import re
import time
import json
import base64
import signal
import logging
import subprocess
from enum import Enum, auto
from pathlib import Path
from typing import Optional, Union
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Chrome binary search paths
CHROME_PATHS = [
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
]


class ArenaPageState(Enum):
    """Possible states of the Arena.ai page."""
    UNKNOWN = auto()
    CLOUDFLARE_CHALLENGE = auto()
    COOKIE_CONSENT = auto()
    HOMEPAGE_LOGGED_OUT = auto()
    HOMEPAGE_LOGGED_IN = auto()
    LOGIN_MODAL = auto()
    VIDEO_PAGE_LOGGED_OUT = auto()
    VIDEO_PAGE_LOGGED_IN = auto()
    VIDEO_GENERATING = auto()
    VIDEO_COMPLETE = auto()
    ERROR = auto()
    RATE_LIMITED = auto()


@dataclass
class PageStateInfo:
    """Current page state with metadata."""
    state: ArenaPageState
    url: str
    detected_at: float = field(default_factory=time.time)
    details: dict = field(default_factory=dict)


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


class ArenaSelectors:
    """
    Central registry of CSS selectors with fallbacks.
    Each selector group has primary and fallback selectors.
    """

    # Cookie Consent
    COOKIE_ACCEPT = [
        'button:has-text("Accept Cookies")',
        'button:has-text("Accept All")',
        'button:has-text("Accept all cookies")',
        'button:has-text("I Accept")',
        'button:has-text("Got it")',
        'button:has-text("OK")',
        '[data-testid="cookie-accept"]',
        '.cookie-consent button',
        '#cookie-consent button',
        'button[class*="cookie"]',
    ]

    # Login Button (on homepage)
    LOGIN_BUTTON = [
        'button:text-is("Login")',
        'button:has-text("Login")',
        'a:has-text("Login")',
        'button:has-text("Sign in")',
        '[data-testid="login-button"]',
        'nav button:first-of-type',
    ]

    # Logged-in Indicators
    LOGGED_IN_INDICATORS = [
        '[data-testid*="user"]',
        '[data-testid*="avatar"]',
        '[data-testid*="profile"]',
        'img[alt*="avatar" i]',
        'img[alt*="profile" i]',
        'button[aria-label*="account" i]',
        'button[aria-label*="profile" i]',
        '.user-menu',
        '.profile-avatar',
        'img[src*="avatar"]',
        'img[src*="profile"]',
    ]

    # Logged-out Indicators
    LOGGED_OUT_INDICATORS = [
        'button:text-is("Login"):visible',
        'button:has-text("Sign up"):visible',
        'a:has-text("Create account"):visible',
    ]

    # Prompt Input (video page)
    PROMPT_INPUT = [
        'textarea',
        'textarea[placeholder*="prompt" i]',
        'textarea[placeholder*="describe" i]',
        '[contenteditable="true"]',
        '[role="textbox"]',
        'div[contenteditable="true"]',
    ]

    # Submit Button
    SUBMIT_BUTTON = [
        'button[type="submit"]',
        'button[aria-label="Submit"]',
        'button[aria-label="Send"]',
        'button:has-text("Generate")',
        'button:has-text("Send")',
        'button:has-text("Create")',
        'form button:last-of-type',
    ]

    # Battle Mode Toggle
    BATTLE_MODE = [
        'button:has-text("Battle Mode")',
        '[aria-label*="Battle"]',
        'button[data-state="on"]:has-text("Battle")',
        '[data-testid*="battle"]',
        'label:has-text("Battle"):has(input[type="checkbox"])',
    ]

    # File Upload
    FILE_INPUT = [
        'input[type="file"]',
        'input[accept*="image"]',
        'input[accept*="video"]',
    ]

    FILE_UPLOAD_BUTTON = [
        'button:has-text("Add files")',
        'button[aria-label="Attach"]',
        'button[aria-label="Upload"]',
        '[aria-label*="file"]',
    ]

    # Cloudflare Challenge
    CLOUDFLARE_INDICATORS = [
        '#challenge-running',
        '#challenge-stage',
        'div[class*="challenge"]',
        'iframe[src*="challenges.cloudflare"]',
        'iframe[src*="turnstile"]',
    ]

    # Rate Limit
    RATE_LIMIT_INDICATORS = [
        ':text("rate limit")',
        ':text("too many requests")',
        ':text("try again later")',
        ':text("exceeded")',
        '.rate-limit-message',
    ]

    # Video Elements
    VIDEO_ELEMENT = [
        'video',
        'video[src]',
        'video source[src]',
        '[src*=".mp4"]',
    ]

    # Error Messages
    ERROR_INDICATORS = [
        ':text("Server failed")',
        ':text("error occurred")',
        ':text("something went wrong")',
        '.error-message',
        '[role="alert"]',
    ]


class ArenaScraperTool:
    """
    Standalone robust Arena.ai scraping tool.

    Design principles:
    - State machine tracks page state
    - Every action has verification
    - Every error saves debug info
    - Fallback selectors for robustness
    - Explicit waits with conditions
    """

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

    def __init__(
        self,
        arena_url: str = "https://arena.ai",
        cdp_host: str = "127.0.0.1",
        cdp_port: int = 9222,
        timeout: int = 300,
        headless: bool = False,
        max_retries: int = 3,
        profile_name: str = "arena_scraper",
        download_dir: str = "",
        docker_chrome: bool = False,
    ):
        self.arena_url = arena_url.rstrip("/")
        self.cdp_host = cdp_host
        self.cdp_port = cdp_port
        self.timeout = timeout
        self.headless = headless
        self.max_retries = max_retries
        self.profile_name = profile_name
        self.docker_chrome = docker_chrome

        from pipeline.config import PROJECT_ROOT
        self.project_root = PROJECT_ROOT

        # Data directories
        self.data_dir = PROJECT_ROOT / "credentials" / "chrome_arena_profile" / profile_name
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self.debug_dir = PROJECT_ROOT / "data" / "debug"
        self.debug_dir.mkdir(parents=True, exist_ok=True)

        self.download_dir = Path(download_dir) if download_dir else PROJECT_ROOT / "data" / "temp_clips"
        self.download_dir.mkdir(parents=True, exist_ok=True)

        # Browser state
        self._chrome_proc: Optional[subprocess.Popen] = None
        self._chrome_log = None
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None

        # Page state tracking
        self._current_state = ArenaPageState.UNKNOWN
        self._state_history: list[PageStateInfo] = []

        # Video URL tracking
        self._known_video_urls: set = set()
        self._intercepted_video_url: Optional[str] = None

    # ═══════════════════════════════════════════════════════════════════
    # Chrome Discovery and Process Management
    # ═══════════════════════════════════════════════════════════════════

    @staticmethod
    def _find_chrome() -> Optional[str]:
        for p in CHROME_PATHS:
            if os.path.isfile(p):
                return p
        return None

    def _remove_stale_locks(self):
        """Remove stale Chrome lock files that prevent startup."""
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock = self.data_dir / name
            if lock.exists() or lock.is_symlink():
                try:
                    lock.unlink()
                except Exception:
                    pass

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

    # ═══════════════════════════════════════════════════════════════════
    # Browser Lifecycle
    # ═══════════════════════════════════════════════════════════════════

    def _launch_chrome(self):
        """Launch a local Chrome process with CDP remote debugging."""
        chrome = self._find_chrome()
        if not chrome:
            raise RuntimeError("Chrome not found - install google-chrome-stable")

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
            # Anti-detection flags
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
        log_path = self.project_root / "data" / "chrome_scraper_stderr.log"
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

    def _connect_playwright(self):
        """Connect Playwright to the running Chrome CDP endpoint."""
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        cdp_url = f"http://{self.cdp_host}:{self.cdp_port}"
        self._browser = self._playwright.chromium.connect_over_cdp(cdp_url)

        if self._browser.contexts:
            self._context = self._browser.contexts[0]
        else:
            self._context = self._browser.new_context()

        # Inject stealth scripts on all pages
        try:
            self._context.add_init_script(self._STEALTH_JS)
            logger.info("Stealth init script registered on context")
        except Exception as e:
            logger.warning("Could not register stealth init script: %s", e)

        if self._context.pages:
            self._page = self._context.pages[0]
        else:
            self._page = self._context.new_page()

        logger.info("Playwright connected to Chrome CDP")

    def start_browser(self) -> bool:
        """Start Chrome and connect Playwright."""
        if self._context is not None:
            return True

        try:
            if self.docker_chrome:
                logger.info("Connecting to Docker Chrome at %s:%d ...", self.cdp_host, self.cdp_port)
                self._connect_playwright()
            else:
                self._launch_chrome()
                self._connect_playwright()

            logger.info("Browser started, profile: %s", self.profile_name)
            return True
        except Exception as e:
            logger.error("Failed to start browser: %s", e)
            self._save_debug_snapshot("browser_start_failed", error=e)
            return False

    def stop_browser(self) -> None:
        """Disconnect Playwright and stop Chrome."""
        try:
            if self._playwright:
                self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

        self._browser = None
        self._context = None
        self._page = None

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

    def _ensure_browser(self):
        """Ensure browser is running."""
        if self._context is None or self._page is None:
            self.start_browser()

    # ═══════════════════════════════════════════════════════════════════
    # Debug Snapshot System
    # ═══════════════════════════════════════════════════════════════════

    def _save_debug_snapshot(
        self,
        prefix: str,
        error: Optional[Exception] = None,
        extra_info: Optional[dict] = None,
    ) -> Path:
        """Save comprehensive debug information. Called on EVERY error."""
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        base_name = f"{prefix}_{timestamp}"

        debug_info = {
            "timestamp": timestamp,
            "prefix": prefix,
            "url": self._safe_get_url(),
            "state": self._current_state.name,
            "state_history": [
                {"state": s.state.name, "url": s.url, "time": s.detected_at}
                for s in self._state_history[-10:]
            ],
        }

        if error:
            debug_info["error"] = {
                "type": type(error).__name__,
                "message": str(error),
            }

        if extra_info:
            debug_info["extra"] = extra_info

        # Save HTML
        html_path = self.debug_dir / f"{base_name}.html"
        try:
            if self._page:
                html_content = self._page.content()
                html_path.write_text(html_content)
                debug_info["html_file"] = str(html_path)
        except Exception as e:
            debug_info["html_error"] = str(e)

        # Save screenshot
        screenshot_path = self.debug_dir / f"{base_name}.png"
        try:
            if self._page:
                self._page.screenshot(path=str(screenshot_path), full_page=True)
                debug_info["screenshot_file"] = str(screenshot_path)
        except Exception as e:
            debug_info["screenshot_error"] = str(e)

        # Save page element analysis
        try:
            if self._page:
                debug_info["visible_buttons"] = self._get_visible_buttons()
                debug_info["visible_inputs"] = self._get_visible_inputs()
                debug_info["iframes"] = self._get_iframe_info()
        except Exception as e:
            debug_info["element_analysis_error"] = str(e)

        # Save JSON
        json_path = self.debug_dir / f"{base_name}.json"
        json_path.write_text(json.dumps(debug_info, indent=2, default=str))

        logger.info("Debug snapshot saved: %s", base_name)
        return json_path

    def _safe_get_url(self) -> str:
        """Safely get current URL."""
        try:
            return self._page.url if self._page else "no_page"
        except Exception:
            return "error_getting_url"

    def _get_visible_buttons(self) -> list[dict]:
        """Get info about visible buttons."""
        return self._page.evaluate("""
            () => {
                return [...document.querySelectorAll('button, [role="button"]')]
                    .filter(b => b.offsetParent !== null)
                    .slice(0, 30)
                    .map(b => ({
                        text: (b.textContent || '').trim().substring(0, 100),
                        class: b.className,
                        id: b.id,
                        ariaLabel: b.getAttribute('aria-label'),
                        dataTestid: b.getAttribute('data-testid'),
                        disabled: b.disabled,
                    }));
            }
        """)

    def _get_visible_inputs(self) -> list[dict]:
        """Get info about visible inputs."""
        return self._page.evaluate("""
            () => {
                return [...document.querySelectorAll('input, textarea, [contenteditable="true"]')]
                    .filter(i => i.offsetParent !== null)
                    .slice(0, 20)
                    .map(i => ({
                        tagName: i.tagName,
                        type: i.type || '',
                        placeholder: i.placeholder || '',
                        id: i.id,
                        name: i.name,
                        class: i.className,
                    }));
            }
        """)

    def _get_iframe_info(self) -> list[dict]:
        """Get info about iframes (for Cloudflare detection)."""
        return self._page.evaluate("""
            () => {
                return [...document.querySelectorAll('iframe')]
                    .slice(0, 10)
                    .map(f => ({
                        src: f.src || '',
                        title: f.title || '',
                        id: f.id,
                        name: f.name,
                    }));
            }
        """)

    # ═══════════════════════════════════════════════════════════════════
    # Element Helpers with Fallback Selectors
    # ═══════════════════════════════════════════════════════════════════

    def _wait_for_element(
        self,
        selectors: list[str],
        name: str,
        timeout: int = 10000,
    ):
        """Try each selector in order until one matches a visible element."""
        deadline = time.time() + (timeout / 1000)

        while time.time() < deadline:
            for sel in selectors:
                try:
                    el = self._page.query_selector(sel)
                    if el and el.is_visible():
                        logger.debug("Found %s with selector: %s", name, sel)
                        return el
                except Exception:
                    continue
            time.sleep(0.2)

        logger.debug("Element not found: %s (tried %d selectors)", name, len(selectors))
        return None

    def _find_and_click(
        self,
        selectors: list[str],
        name: str,
        timeout: int = 10000,
        wait_after: float = 0.5,
    ) -> bool:
        """Find element and click with JS fallback."""
        el = self._wait_for_element(selectors, name, timeout)
        if not el:
            return False

        try:
            el.scroll_into_view_if_needed()
            time.sleep(0.1)
            el.click()
            logger.info("Clicked %s", name)
            time.sleep(wait_after)
            return True
        except Exception as e:
            logger.debug("Normal click failed for %s: %s, trying JS click", name, e)

        # JS click fallback
        try:
            el.evaluate("e => e.click()")
            logger.info("Clicked %s (via JS)", name)
            time.sleep(wait_after)
            return True
        except Exception as e:
            logger.warning("JS click also failed for %s: %s", name, e)
            return False

    def _find_and_fill(
        self,
        selectors: list[str],
        text: str,
        name: str,
        clear_first: bool = True,
        timeout: int = 10000,
    ) -> bool:
        """Find input element and fill with text."""
        el = self._wait_for_element(selectors, name, timeout)
        if not el:
            return False

        try:
            el.scroll_into_view_if_needed()
            el.evaluate("el => el.focus()")

            if clear_first:
                self._page.keyboard.press("Control+a")
                self._page.keyboard.press("Backspace")
                time.sleep(0.1)

            el.fill(text)
            return True
        except Exception as e:
            logger.warning("Failed to fill %s: %s", name, e)
            return False

    # ═══════════════════════════════════════════════════════════════════
    # State Detection
    # ═══════════════════════════════════════════════════════════════════

    def _detect_page_state(self) -> PageStateInfo:
        """Detect current page state with comprehensive checks."""
        url = self._safe_get_url()
        details = {}

        # Check Cloudflare first (highest priority)
        if self._is_cloudflare_challenge():
            state = ArenaPageState.CLOUDFLARE_CHALLENGE
            details["cloudflare"] = True

        # Check for rate limiting
        elif self._is_rate_limited():
            state = ArenaPageState.RATE_LIMITED
            details["rate_limited"] = True

        # Check cookie consent
        elif self._has_cookie_consent_banner():
            state = ArenaPageState.COOKIE_CONSENT
            details["cookie_banner"] = True

        # Check login modal
        elif self._has_login_modal():
            state = ArenaPageState.LOGIN_MODAL
            details["login_modal"] = True

        # Check if on video page
        elif "/video" in url.lower():
            if self._is_logged_in():
                state = ArenaPageState.VIDEO_PAGE_LOGGED_IN
            else:
                state = ArenaPageState.VIDEO_PAGE_LOGGED_OUT

        # Homepage checks
        elif "arena.ai" in url.lower() and "/video" not in url.lower():
            if self._is_logged_in():
                state = ArenaPageState.HOMEPAGE_LOGGED_IN
            else:
                state = ArenaPageState.HOMEPAGE_LOGGED_OUT

        else:
            state = ArenaPageState.UNKNOWN

        state_info = PageStateInfo(state=state, url=url, details=details)
        self._current_state = state
        self._state_history.append(state_info)

        logger.debug("Page state: %s (URL: %s)", state.name, url[:80])
        return state_info

    def _is_cloudflare_challenge(self) -> bool:
        """Detect Cloudflare challenge with multiple methods."""
        try:
            # Check for challenge elements
            for sel in ArenaSelectors.CLOUDFLARE_INDICATORS:
                el = self._page.query_selector(sel)
                if el:
                    return True

            # Check page text
            text = self._page.evaluate("() => document.body?.innerText || ''").lower()
            cf_patterns = [
                "checking your browser",
                "just a moment",
                "verify you are human",
                "please wait",
                "ddos protection",
                "ray id:",
                "cloudflare",
            ]
            for pattern in cf_patterns:
                if pattern in text:
                    return True

            return False
        except Exception:
            return False

    def _is_rate_limited(self) -> bool:
        """Detect rate limiting."""
        try:
            for sel in ArenaSelectors.RATE_LIMIT_INDICATORS:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    return True

            text = self._page.evaluate("() => document.body?.innerText || ''").lower()
            rate_patterns = ["rate limit", "too many requests", "try again later"]
            for pattern in rate_patterns:
                if pattern in text:
                    return True

            return False
        except Exception:
            return False

    def _has_cookie_consent_banner(self) -> bool:
        """Check for cookie consent banner."""
        for sel in ArenaSelectors.COOKIE_ACCEPT:
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    return True
            except Exception:
                continue
        return False

    def _has_login_modal(self) -> bool:
        """Check for login modal/dialog."""
        try:
            # Check for modal with login form
            modals = self._page.query_selector_all('[role="dialog"], .modal, [data-modal]')
            for modal in modals:
                if modal.is_visible():
                    text = modal.inner_text().lower()
                    if "login" in text or "sign in" in text:
                        return True
            return False
        except Exception:
            return False

    def _is_logged_in(self) -> bool:
        """Check if user is logged in (including anonymous authentication)."""
        # First check: if we're on a login page URL, definitely not logged in
        url = self._safe_get_url().lower()
        if any(path in url for path in ["/login", "/signin", "/auth/", "/signup"]):
            return False

        # Second check: Check for arena auth cookie (works for both logged-in and anonymous users)
        try:
            cookies = self._context.cookies(["https://arena.ai"])
            for cookie in cookies:
                if cookie.get("name") == "arena-auth-prod-v1" and cookie.get("value"):
                    # Validate token hasn't expired
                    value = cookie.get("value", "")
                    if value.startswith("base64-"):
                        import base64
                        import json
                        try:
                            decoded = base64.b64decode(value[7:]).decode('utf-8')
                            token_data = json.loads(decoded)
                            expires_at = token_data.get("expires_at", 0)
                            if expires_at > time.time():
                                logger.debug("Valid arena-auth-prod-v1 cookie found (anonymous or logged-in)")
                                return True
                        except Exception as e:
                            logger.debug("Failed to decode auth token: %s", e)
        except Exception as e:
            logger.debug("Cookie check failed: %s", e)

        # Third check: look for logged-in indicators (user with profile)
        for sel in ArenaSelectors.LOGGED_IN_INDICATORS:
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    logger.debug("Logged in indicator found: %s", sel)
                    return True
            except Exception:
                continue

        # Fourth check: try accessing /video page to see if we can interact
        # Note: Skip logged-out indicator check for now since anonymous users still show Login button
        current_url = self._safe_get_url()
        if "/video" not in current_url.lower():
            try:
                self._page.goto(f"{self.arena_url}/video", wait_until="domcontentloaded", timeout=15000)
                time.sleep(2)
            except Exception:
                return False

        # Check for prompt input (indicates logged in access to video page)
        try:
            prompt_input = self._page.query_selector('textarea[placeholder*="Ask" i], textarea, [contenteditable="true"]')
            if prompt_input and prompt_input.is_visible():
                logger.debug("Found prompt input - user is logged in")
                return True
        except Exception:
            pass

        # Fifth check: look for logged-out indicators (visible login button = not logged in)
        # Only check this AFTER checking for video page access, since anonymous users show Login button
        for sel in ArenaSelectors.LOGGED_OUT_INDICATORS:
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    logger.debug("Logged out indicator found: %s", sel)
                    return False
            except Exception:
                continue

        # Sixth check: page text analysis
        try:
            text = self._page.evaluate("() => document.body?.innerText || ''").lower()
            # If we see login/signup prompts, not logged in
            if any(phrase in text for phrase in ["log in", "sign in", "sign up", "create account"]):
                return False
            # If we see user-specific content, logged in
            if any(phrase in text for phrase in ["dashboard", "settings", "profile", "logout"]):
                return True
        except Exception:
            pass

        # Default: assume not logged in if unclear
        logger.debug("Login state unclear - assuming not logged in")
        return False

    # ═══════════════════════════════════════════════════════════════════
    # Cloudflare and Cookie Consent Handling
    # ═══════════════════════════════════════════════════════════════════

    def _handle_cloudflare(self, timeout: int = 90) -> bool:
        """Wait for Cloudflare challenge to resolve."""
        start = time.time()
        last_log = 0

        while time.time() - start < timeout:
            if not self._is_cloudflare_challenge():
                elapsed = time.time() - start
                if elapsed > 1:
                    logger.info("Cloudflare resolved after %.1fs", elapsed)
                return True

            elapsed = time.time() - start
            if elapsed - last_log >= 10:
                logger.info("Waiting for Cloudflare... (%.0fs / %ds)", elapsed, timeout)
                last_log = elapsed

            time.sleep(1)

        logger.warning("Cloudflare timeout after %ds", timeout)
        self._save_debug_snapshot("cloudflare_timeout")
        return False

    def _handle_cookie_consent(self) -> bool:
        """Accept cookie consent if present."""
        if not self._has_cookie_consent_banner():
            return True

        logger.info("Cookie consent banner detected, accepting...")

        # Try clicking accept button
        if self._find_and_click(ArenaSelectors.COOKIE_ACCEPT, "cookie accept", timeout=5000):
            time.sleep(1)
            return True

        # JS fallback - click any button with accept-like text
        try:
            clicked = self._page.evaluate("""
                () => {
                    const btns = [...document.querySelectorAll('button')];
                    for (const btn of btns) {
                        const txt = btn.textContent.toLowerCase();
                        if (txt.includes('accept') || txt.includes('got it') || txt.includes('ok')) {
                            btn.click();
                            return true;
                        }
                    }
                    return false;
                }
            """)
            if clicked:
                logger.info("Cookie consent accepted via JS")
                time.sleep(1)
                return True
        except Exception as e:
            logger.warning("JS cookie accept failed: %s", e)

        return False

    # ═══════════════════════════════════════════════════════════════════
    # Cookie Injection
    # ═══════════════════════════════════════════════════════════════════

    def apply_account_cookies(self, cookies: list[dict]) -> bool:
        """Apply stored account cookies with proper flow."""
        self._ensure_browser()
        logger.info("Applying %d account cookies...", len(cookies))

        try:
            # Step 1: Navigate to the domain (required for cookies to be associated)
            logger.info("Step 1: Navigating to %s", self.arena_url)
            self._page.goto(self.arena_url, wait_until="domcontentloaded", timeout=60000)
            time.sleep(2)

            # Step 2: Wait for page to stabilize
            logger.info("Step 2: Waiting for page to stabilize")
            self._wait_for_page_stable()

            # Step 3: Handle Cloudflare if present
            logger.info("Step 3: Checking for Cloudflare")
            if self._is_cloudflare_challenge():
                if not self._handle_cloudflare(timeout=90):
                    self._save_debug_snapshot("cookie_cloudflare_failed")
                    return False

            # Step 4: Accept cookie consent BEFORE applying auth cookies
            logger.info("Step 4: Handling cookie consent")
            self._handle_cookie_consent()
            time.sleep(1)

            # Step 5: Clear existing cookies
            logger.info("Step 5: Clearing existing cookies")
            self._context.clear_cookies()
            time.sleep(0.5)

            # Step 6: Add new cookies
            logger.info("Step 6: Adding %d auth cookies", len(cookies))
            self._context.add_cookies(cookies)

            # Step 7: Refresh the page to apply cookies
            logger.info("Step 7: Refreshing page to apply cookies")
            self._page.reload(wait_until="domcontentloaded", timeout=60000)
            time.sleep(3)

            # Step 8: Wait for page to stabilize again
            logger.info("Step 8: Waiting for page to stabilize")
            self._wait_for_page_stable()

            # Step 9: Handle Cloudflare again if it appeared
            if self._is_cloudflare_challenge():
                logger.info("Step 9: Handling Cloudflare after reload")
                self._handle_cloudflare(timeout=60)

            # Step 10: Accept cookie consent again if reappeared
            self._handle_cookie_consent()

            # Step 11: Verify login state
            logger.info("Step 11: Verifying login state")
            state = self._detect_page_state()

            if state.state in (ArenaPageState.HOMEPAGE_LOGGED_IN, ArenaPageState.VIDEO_PAGE_LOGGED_IN):
                logger.info("Successfully applied cookies - user is logged in")
                return True
            elif state.state in (ArenaPageState.HOMEPAGE_LOGGED_OUT, ArenaPageState.VIDEO_PAGE_LOGGED_OUT):
                logger.warning("Cookies applied but user does not appear to be logged in")
                self._save_debug_snapshot("cookie_apply_not_logged_in")
                return False
            else:
                logger.warning("Cookies applied but page state is: %s", state.state.name)
                self._save_debug_snapshot("cookie_apply_unexpected_state")
                return True  # Proceed anyway, might still work

        except Exception as e:
            logger.error("Cookie application failed: %s", e)
            self._save_debug_snapshot("cookie_apply_error", error=e)
            return False

    def _wait_for_page_stable(self, timeout: int = 10):
        """Wait for page to stabilize (network idle + no DOM mutations)."""
        try:
            self._page.wait_for_load_state("networkidle", timeout=timeout * 1000)
        except Exception:
            pass  # Timeout is ok, we tried
        time.sleep(0.5)

    def get_auth_cookies(self) -> list[dict]:
        """Get current authentication cookies."""
        self._ensure_browser()
        try:
            return self._context.cookies()
        except Exception:
            return []

    # ═══════════════════════════════════════════════════════════════════
    # Video Generation
    # ═══════════════════════════════════════════════════════════════════

    def generate_clip(
        self,
        prompt_text: str,
        output_path: Union[str, Path],
        reference_frames: Optional[list] = None,
        clip_duration: float = 7.0,
    ) -> GenerationResult:
        """Generate a video clip from Arena.ai."""
        start_time = time.time()
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        for attempt in range(self.max_retries):
            try:
                logger.info("Generation attempt %d/%d for: %s",
                           attempt + 1, self.max_retries, output_path.name)

                # Step 1: Navigate to /video page
                if not self._ensure_on_video_page():
                    raise RuntimeError("Failed to navigate to video page")

                # Step 2: Verify logged in
                state = self._detect_page_state()
                if state.state == ArenaPageState.VIDEO_PAGE_LOGGED_OUT:
                    raise RuntimeError("Not logged in - need to apply cookies first")
                elif state.state == ArenaPageState.RATE_LIMITED:
                    return GenerationResult(
                        success=False,
                        error="Rate limited",
                        rate_limited=True,
                        generation_time=time.time() - start_time,
                    )
                elif state.state != ArenaPageState.VIDEO_PAGE_LOGGED_IN:
                    logger.warning("Unexpected state: %s, proceeding anyway", state.state.name)

                # Step 3: Disable battle mode
                self._disable_battle_mode()

                # Step 4: Upload reference frames
                if reference_frames:
                    valid_frames = [f for f in reference_frames if Path(f).exists()]
                    if valid_frames:
                        self._upload_reference_frames(valid_frames[-1:])

                # Step 5: Get current video URLs before generation
                before_urls = self._get_all_video_urls()

                # Step 6: Fill prompt and submit
                if not self._fill_and_submit_prompt(prompt_text):
                    raise RuntimeError("Failed to fill/submit prompt")

                # Step 7: Wait for new video
                new_url = self._wait_for_new_video(before_urls)
                if not new_url:
                    state = self._detect_page_state()
                    if state.state == ArenaPageState.RATE_LIMITED:
                        return GenerationResult(
                            success=False,
                            error="Rate limited during generation",
                            rate_limited=True,
                            generation_time=time.time() - start_time,
                        )
                    raise RuntimeError("Video generation timed out")

                # Step 8: Download video
                if not self._download_video(new_url, output_path):
                    raise RuntimeError("Failed to download video")

                gen_time = time.time() - start_time
                logger.info("Generation successful: %s (%.1fs)", output_path.name, gen_time)

                return GenerationResult(
                    success=True,
                    video_path=str(output_path),
                    generation_time=gen_time,
                    prompt_used=prompt_text[:500],
                    summary=f"Generated {clip_duration}s clip",
                )

            except Exception as e:
                logger.error("Attempt %d failed: %s", attempt + 1, e)
                self._save_debug_snapshot(f"gen_attempt_{attempt + 1}", error=e)

                if attempt < self.max_retries - 1:
                    time.sleep(5)
                    continue

                return GenerationResult(
                    success=False,
                    error=str(e),
                    generation_time=time.time() - start_time,
                    prompt_used=prompt_text[:500],
                )

        return GenerationResult(
            success=False,
            error="Exhausted retries",
            generation_time=time.time() - start_time,
        )

    def _ensure_on_video_page(self) -> bool:
        """Navigate to /video page with verification."""
        video_url = f"{self.arena_url}/video"
        current_url = self._safe_get_url()

        if "/video" not in current_url.lower():
            logger.info("Navigating to %s", video_url)
            self._page.goto(video_url, wait_until="domcontentloaded", timeout=60000)

        self._wait_for_page_stable()

        # Handle any challenges
        self._handle_cloudflare(timeout=60)
        self._handle_cookie_consent()

        # Wait for prompt input to appear
        el = self._wait_for_element(
            ArenaSelectors.PROMPT_INPUT,
            "prompt input",
            timeout=30000,
        )

        if not el:
            self._save_debug_snapshot("video_page_no_input")
            return False

        return True

    def _disable_battle_mode(self) -> bool:
        """Disable battle mode if enabled."""
        for sel in ArenaSelectors.BATTLE_MODE:
            try:
                el = self._page.query_selector(sel)
                if el and el.is_visible():
                    state = el.get_attribute("data-state") or ""
                    aria_pressed = el.get_attribute("aria-pressed") or ""

                    if state == "on" or aria_pressed == "true":
                        el.click()
                        time.sleep(1)
                        logger.info("Disabled battle mode")
                        return True
            except Exception:
                continue
        return False

    def _upload_reference_frames(self, frame_paths: list) -> bool:
        """Upload reference frame images."""
        paths = [str(Path(p)) for p in frame_paths if Path(p).exists()]
        if not paths:
            return False

        # Try direct file input
        file_input = self._wait_for_element(
            ArenaSelectors.FILE_INPUT,
            "file input",
            timeout=5000,
        )

        if file_input:
            try:
                file_input.set_input_files(paths)
                logger.info("Uploaded %d reference frames", len(paths))
                time.sleep(2 + len(paths))
                return True
            except Exception as e:
                logger.warning("Direct file input failed: %s", e)

        # Try clicking upload button first
        if self._find_and_click(ArenaSelectors.FILE_UPLOAD_BUTTON, "upload button", timeout=3000):
            time.sleep(1)
            file_input = self._wait_for_element(ArenaSelectors.FILE_INPUT, "file input", timeout=5000)
            if file_input:
                try:
                    file_input.set_input_files(paths)
                    logger.info("Uploaded %d reference frames (via button)", len(paths))
                    time.sleep(2 + len(paths))
                    return True
                except Exception as e:
                    logger.warning("File upload via button failed: %s", e)

        logger.warning("Could not upload reference frames")
        return False

    def _fill_and_submit_prompt(self, prompt_text: str) -> bool:
        """Fill prompt and submit generation."""
        # Fill prompt
        if not self._find_and_fill(
            ArenaSelectors.PROMPT_INPUT,
            prompt_text,
            "prompt input",
            clear_first=True,
        ):
            return False

        time.sleep(0.5)
        logger.info("Typed prompt (%d chars): %s...", len(prompt_text), prompt_text[:80])

        # Submit
        if self._find_and_click(ArenaSelectors.SUBMIT_BUTTON, "submit button", timeout=5000, wait_after=0.5):
            logger.info("Submitted via button")
            return True

        # Fallback: keyboard shortcut
        try:
            self._page.keyboard.press("Control+Enter")
            logger.info("Submitted via Ctrl+Enter")
            time.sleep(1)
            return True
        except Exception as e:
            logger.warning("Keyboard submit failed: %s", e)

        return False

    def _get_all_video_urls(self) -> set:
        """Get all current video URLs on page."""
        try:
            return set(self._page.evaluate("""
                () => {
                    const urls = new Set();
                    document.querySelectorAll('video').forEach(v => {
                        const s = v.src || v.currentSrc || '';
                        if (s) urls.add(s);
                        v.querySelectorAll('source').forEach(src => {
                            if (src.src) urls.add(src.src);
                        });
                    });
                    document.querySelectorAll('[src*=".mp4"]').forEach(el => {
                        const s = el.src || el.getAttribute('src');
                        if (s) urls.add(s);
                    });
                    return [...urls].filter(u => u && !u.includes('thumbnail'));
                }
            """))
        except Exception:
            return set()

    def _wait_for_new_video(self, before_urls: set) -> Optional[str]:
        """Wait for new video URL using network interception + DOM polling."""
        self._intercepted_video_url = None

        def on_response(response):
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
                if is_video and self._intercepted_video_url is None:
                    self._intercepted_video_url = url
                    logger.info("Video intercepted: %s", url[:120])
            except Exception:
                pass

        self._page.on("response", on_response)

        start = time.time()
        last_progress_log = 0

        try:
            while time.time() - start < self.timeout:
                # Check intercepted URL
                if self._intercepted_video_url:
                    logger.info("Video detected via network in %.1fs", time.time() - start)
                    return self._intercepted_video_url

                # DOM fallback
                current_urls = self._get_all_video_urls()
                new_urls = current_urls - before_urls - self._known_video_urls
                if new_urls:
                    url = next(iter(new_urls))
                    logger.info("Video detected via DOM in %.1fs: %s", time.time() - start, url[:120])
                    return url

                # Check for errors/rate limit
                elapsed = time.time() - start
                if elapsed > 10:
                    state = self._detect_page_state()
                    if state.state == ArenaPageState.RATE_LIMITED:
                        return None

                # Progress logging
                if elapsed - last_progress_log >= 30:
                    logger.info("Waiting for video... (%.0fs / %ds)", elapsed, self.timeout)
                    last_progress_log = elapsed

                time.sleep(0.5)
        finally:
            try:
                self._page.remove_listener("response", on_response)
            except Exception:
                pass

        logger.warning("Video generation timed out after %ds", self.timeout)
        self._save_debug_snapshot("video_timeout")
        return None

    def _download_video(self, video_url: str, output_path: Path) -> bool:
        """Download video with multiple fallback methods."""
        # Method 1: JS fetch (preserves cookies)
        if video_url.startswith("http"):
            try:
                result = self._page.evaluate("""async (url) => {
                    try {
                        const r = await fetch(url, {credentials: 'include'});
                        if (!r.ok) return {error: 'HTTP ' + r.status};
                        const buf = await r.arrayBuffer();
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        for (let i = 0; i < bytes.length; i += 8192) {
                            bin += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i + 8192, bytes.length)));
                        }
                        return {b64: btoa(bin), size: bytes.length};
                    } catch(e) { return {error: e.message}; }
                }""", video_url)

                if result and "b64" in result:
                    video_bytes = base64.b64decode(result["b64"])
                    output_path.write_bytes(video_bytes)
                    size_kb = len(video_bytes) / 1024
                    if size_kb > 50:
                        logger.info("Downloaded via JS fetch: %.1f KB", size_kb)
                        return True
            except Exception as e:
                logger.debug("JS fetch failed: %s", e)

        # Method 2: Playwright request
        if video_url.startswith("http"):
            try:
                resp = self._page.request.get(video_url)
                if resp.ok:
                    data = resp.body()
                    if len(data) > 50_000:
                        output_path.write_bytes(data)
                        logger.info("Downloaded via request: %.1f KB", len(data) / 1024)
                        return True
            except Exception as e:
                logger.debug("Request download failed: %s", e)

        # Method 3: curl with cookies
        if video_url.startswith("http"):
            try:
                cookies = self._context.cookies()
                cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                user_agent = self._page.evaluate("() => navigator.userAgent")

                result = subprocess.run(
                    ["curl", "-sL", "-o", str(output_path),
                     "-H", f"Cookie: {cookie_str}",
                     "-H", f"User-Agent: {user_agent}",
                     "-H", f"Referer: {self.arena_url}/video",
                     video_url],
                    capture_output=True,
                    timeout=120,
                )

                if output_path.exists() and output_path.stat().st_size > 50_000:
                    logger.info("Downloaded via curl: %.1f KB", output_path.stat().st_size / 1024)
                    return True
            except Exception as e:
                logger.debug("curl download failed: %s", e)

        # Method 4: blob URL
        if video_url.startswith("blob:"):
            try:
                b64 = self._page.evaluate("""async (url) => {
                    const r = await fetch(url);
                    const buf = await r.arrayBuffer();
                    const bytes = new Uint8Array(buf);
                    let bin = '';
                    for (let i = 0; i < bytes.length; i += 8192) {
                        bin += String.fromCharCode.apply(null, bytes.subarray(i, Math.min(i + 8192, bytes.length)));
                    }
                    return btoa(bin);
                }""", video_url)

                if b64:
                    video_bytes = base64.b64decode(b64)
                    output_path.write_bytes(video_bytes)
                    if len(video_bytes) > 50_000:
                        logger.info("Downloaded blob: %.1f KB", len(video_bytes) / 1024)
                        return True
            except Exception as e:
                logger.debug("Blob download failed: %s", e)

        logger.error("All download methods failed for: %s", video_url[:120])
        self._save_debug_snapshot("download_failed", extra_info={"video_url": video_url[:200]})
        return False

    # ═══════════════════════════════════════════════════════════════════
    # Context Manager Support
    # ═══════════════════════════════════════════════════════════════════

    def __enter__(self):
        self.start_browser()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop_browser()
        return False
