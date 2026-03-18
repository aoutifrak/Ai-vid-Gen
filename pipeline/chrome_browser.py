"""
chrome_browser.py — Shared Chrome browser launcher for browser-based uploaders.

Provides a simple helper to launch a real Chrome process with CDP
and connect Playwright to it. Used by youtube_uploader, tiktok_uploader,
and facebook_uploader.
"""

import os
import signal
import time
import logging
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CHROME_PATHS = [
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
]

# Base port — each service offsets from here
_BASE_PORT = 9230


def find_chrome() -> Optional[str]:
    """Find the Chrome/Chromium binary on the system."""
    for p in CHROME_PATHS:
        if os.path.isfile(p):
            return p
    return None


def _kill_port(port: int):
    """Kill any process using the given port."""
    try:
        result = subprocess.run(
            ["lsof", "-ti", f":{port}"],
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


def _remove_locks(profile_dir: Path):
    """Remove stale Chrome lock files."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = profile_dir / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass


class ChromeBrowser:
    """
    Manage a Chrome browser instance with CDP for Playwright automation.

    Usage:
        cb = ChromeBrowser(profile_dir=..., cdp_port=9230)
        ctx = cb.start()    # launches Chrome, connects Playwright, returns context
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        # ... do stuff with page ...
        cb.stop()           # kills Chrome, disconnects Playwright
    """

    def __init__(
        self,
        profile_dir: Path,
        cdp_port: int = _BASE_PORT,
        headless: bool = False,
    ):
        self.profile_dir = Path(profile_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.cdp_port = cdp_port
        self.headless = headless

        self._chrome_proc: Optional[subprocess.Popen] = None
        self._chrome_log = None
        self._playwright = None
        self._browser = None
        self._ctx = None

    def start(self):
        """Launch Chrome, connect Playwright, return the browser context."""
        chrome = find_chrome()
        if not chrome:
            raise RuntimeError(
                "Chrome not found — install google-chrome-stable"
            )

        _kill_port(self.cdp_port)
        _remove_locks(self.profile_dir)

        if not self.headless and not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        cmd = [
            chrome,
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-default-apps",
            "--disable-hang-monitor",
            "--disable-popup-blocking",
            "--disable-sync",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-setuid-sandbox",
            "--window-size=1280,900",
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

        log_path = self.profile_dir.parent / f"chrome_{self.cdp_port}_stderr.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._chrome_log = open(log_path, "w")
        self._chrome_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=self._chrome_log,
        )

        # Wait for CDP
        import urllib.request
        for i in range(30):
            time.sleep(1)
            try:
                resp = urllib.request.urlopen(
                    f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=2
                )
                if "webSocketDebuggerUrl" in resp.read().decode():
                    logger.info("Chrome CDP ready on port %d (took %ds)", self.cdp_port, i + 1)
                    break
            except Exception:
                pass
        else:
            raise RuntimeError(f"Chrome did not start on CDP port {self.cdp_port}")

        # Connect Playwright
        from playwright.sync_api import sync_playwright
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self.cdp_port}"
        )

        if self._browser.contexts:
            self._ctx = self._browser.contexts[0]
        else:
            self._ctx = self._browser.new_context()

        # Register anti-fingerprint stealth script
        _STEALTH_INIT = """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        if (!window.chrome) window.chrome = {};
        if (!window.chrome.runtime) window.chrome.runtime = { connect: () => {}, sendMessage: () => {} };
        Object.defineProperty(navigator, 'plugins', {
            get: () => { const a=[{name:'Chrome PDF Plugin'},{name:'Chrome PDF Viewer'},{name:'Native Client'}]; a.item=i=>a[i]; a.namedItem=n=>a.find(p=>p.name===n); a.refresh=()=>{}; return a; }
        });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US','en'] });
        Object.defineProperty(navigator, 'platform',  { get: () => 'Linux x86_64' });
        Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
        Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
        """
        try:
            self._ctx.add_init_script(_STEALTH_INIT)
            for p in self._ctx.pages:
                try:
                    p.evaluate(_STEALTH_INIT)
                except Exception:
                    pass
            logger.info("Stealth fingerprint patches applied")
        except Exception as e:
            logger.warning("Could not apply stealth patches: %s", e)

        return self._ctx

    def stop(self):
        """Disconnect Playwright and kill Chrome."""
        try:
            if self._playwright:
                self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

        self._browser = None
        self._ctx = None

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

    def start_for_auth(self, url: str):
        """
        Launch Chrome headed for interactive authentication.
        Blocks until the user closes the browser window.
        """
        chrome = find_chrome()
        if not chrome:
            raise RuntimeError("Chrome not found — install google-chrome-stable")

        _kill_port(self.cdp_port)
        _remove_locks(self.profile_dir)

        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        cmd = [
            chrome,
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--window-size=1280,900",
            url,
        ]

        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc.wait()  # Block until user closes Chrome
