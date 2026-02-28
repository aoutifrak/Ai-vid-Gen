"""
chatgpt_client.py — Browser automation for ChatGPT via Chrome CDP.

Connects to a real Chrome browser (separate instance from Grok) and
interacts with chatgpt.com to send messages and receive responses.
The user must log in to ChatGPT manually once; after that the session
cookies are preserved in a dedicated Chrome profile.

Uses a DIFFERENT CDP port (9223) so it can run alongside the Grok
Chrome instance (port 9222).
"""

import os
import re
import time
import signal
import logging
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CHATGPT_CDP_PORT = 9223
CHATGPT_URL = "https://chatgpt.com"

CHROME_PATHS = [
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
]


class ChatGPTClient:
    """
    Interact with ChatGPT through a real Chrome browser via CDP.

    Lifecycle:
      1. start()        — launch Chrome + connect Playwright
      2. new_chat()     — open a fresh ChatGPT conversation
      3. send_message() — type a message and wait for the response
      4. get_chat_url() — return the current conversation URL
      5. stop()         — close everything
    """

    def __init__(
        self,
        profile_dir: Optional[Path] = None,
        headless: bool = False,
        cdp_port: int = CHATGPT_CDP_PORT,
    ):
        from pipeline.config import PROJECT_ROOT
        self.project_root = PROJECT_ROOT
        self.cdp_port = cdp_port
        self.headless = headless

        self._profile_dir = profile_dir or (
            PROJECT_ROOT / "credentials" / "chrome_chatgpt_profile"
        )
        self._profile_dir.mkdir(parents=True, exist_ok=True)

        self._chrome_proc: Optional[subprocess.Popen] = None
        self._chrome_log = None
        self._playwright = None
        self._browser = None
        self._ctx = None
        self._page = None

    # ── Chrome launch ────────────────────────────────────────────

    def _find_chrome(self) -> Optional[str]:
        for p in CHROME_PATHS:
            if os.path.isfile(p):
                return p
        return None

    def _kill_existing_debug(self):
        """Kill any Chrome using our CDP port."""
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

    def _launch_chrome(self):
        chrome = self._find_chrome()
        if not chrome:
            raise RuntimeError("Chrome not found — install google-chrome-stable")

        self._kill_existing_debug()

        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        # Remove stale lock
        lock = self._profile_dir / "SingletonLock"
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass

        cmd = [
            chrome,
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self._profile_dir}",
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
        ]
        if self.headless:
            cmd.append("--headless=new")

        cmd.append("about:blank")

        logger.info("Launching ChatGPT Chrome on CDP port %d ...", self.cdp_port)
        log_path = self.project_root / "data" / "chatgpt_chrome_stderr.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._chrome_log = open(log_path, "w")
        self._chrome_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=self._chrome_log,
        )

        import urllib.request
        for i in range(30):
            time.sleep(1)
            try:
                resp = urllib.request.urlopen(
                    f"http://127.0.0.1:{self.cdp_port}/json/version", timeout=2
                )
                if "webSocketDebuggerUrl" in resp.read().decode():
                    logger.info("ChatGPT Chrome CDP ready (took %ds)", i + 1)
                    return
            except Exception:
                pass
        raise RuntimeError(f"ChatGPT Chrome did not start on port {self.cdp_port}")

    # ── Playwright connection ────────────────────────────────────

    def start(self):
        """Launch Chrome and connect Playwright."""
        if self._browser:
            return

        self._launch_chrome()

        from playwright.sync_api import sync_playwright
        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.connect_over_cdp(
            f"http://127.0.0.1:{self.cdp_port}"
        )

        if self._browser.contexts:
            self._ctx = self._browser.contexts[0]
        else:
            self._ctx = self._browser.new_context()

        if self._ctx.pages:
            self._page = self._ctx.pages[0]
        else:
            self._page = self._ctx.new_page()

        logger.info("ChatGPT browser connected")

    def stop(self):
        """Close Playwright and kill Chrome."""
        try:
            if self._playwright:
                self._playwright.stop()
                self._playwright = None
        except Exception:
            pass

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

        self._browser = None
        self._ctx = None
        self._page = None
        logger.info("ChatGPT browser stopped")

    # ── Helpers ──────────────────────────────────────────────────

    def _dismiss_popups(self):
        """Dismiss any overlays, modals, or upgrade prompts that ChatGPT shows."""
        try:
            # 1. Handle the rate-limit / auth modal overlay specifically
            #    This modal has id="modal-no-auth-rate-limit" and blocks all clicks
            for modal_sel in [
                '#modal-no-auth-rate-limit',
                'div[data-state="open"].fixed.inset-0.z-50',
                'div[role="dialog"]',
            ]:
                try:
                    modal = self._page.query_selector(modal_sel)
                    if modal and modal.is_visible():
                        # Try clicking buttons inside the modal
                        for btn_text in ['Close', 'OK', 'Got it', 'Dismiss', 'Log in', 'Sign up', 'Stay logged out', 'Maybe later', 'No thanks']:
                            try:
                                btn = modal.query_selector(f'button:has-text("{btn_text}")')
                                if btn and btn.is_visible():
                                    btn.click()
                                    time.sleep(1)
                                    logger.info("Dismissed modal via '%s' button", btn_text)
                                    return
                            except Exception:
                                pass
                        # If no button found, try clicking outside the modal or pressing Escape
                        try:
                            self._page.keyboard.press("Escape")
                            time.sleep(1)
                            logger.info("Dismissed modal via Escape key")
                        except Exception:
                            pass
                        # Try removing the modal via JS as last resort
                        try:
                            self._page.evaluate(f'document.querySelector("{modal_sel}")?.remove()')
                            time.sleep(0.5)
                            logger.info("Removed modal overlay via JS: %s", modal_sel)
                        except Exception:
                            pass
                except Exception:
                    pass

            # 2. Generic dismiss buttons
            dismiss_sels = [
                'button[aria-label="Close"]',
                'button[aria-label="Dismiss"]',
                '[data-testid="close-button"]',
                'button:has-text("Stay logged out")',
                'button:has-text("Maybe later")',
                'button:has-text("No thanks")',
                'button:has-text("Dismiss")',
                'button:has-text("Got it")',
                'button:has-text("OK")',
            ]
            for sel in dismiss_sels:
                try:
                    btns = self._page.query_selector_all(sel)
                    for btn in btns:
                        if btn.is_visible():
                            btn.click()
                            time.sleep(0.5)
                            logger.debug("Dismissed popup via: %s", sel)
                except Exception:
                    pass
        except Exception:
            pass

    def _wait_for_input(self, timeout: int = 30000):
        """Wait for the ChatGPT ProseMirror input to be ready and visible.

        Returns the element handle, or None on failure.
        """
        # Primary selector: the visible ProseMirror contenteditable DIV
        # (NOT the hidden fallback textarea)
        sels = [
            "#prompt-textarea",
            "div.ProseMirror[contenteditable='true']",
        ]

        deadline = time.time() + (timeout / 1000)
        while time.time() < deadline:
            # Dismiss any popups each iteration
            self._dismiss_popups()

            for sel in sels:
                try:
                    el = self._page.query_selector(sel)
                    if el and el.is_visible():
                        return el
                except Exception:
                    pass
            time.sleep(1)

        logger.error("ChatGPT input not found/visible after %dms", timeout)
        return None

    # ── ChatGPT interaction ──────────────────────────────────────

    def is_logged_in(self) -> bool:
        """Check if user is logged into ChatGPT."""
        try:
            self._page.goto(CHATGPT_URL, timeout=30000)
            time.sleep(5)

            url = self._page.url
            # If redirected to auth page, not logged in
            if "auth" in url or "login" in url:
                return False

            # Dismiss any popups/modals that ChatGPT may show
            self._dismiss_popups()

            # The real input is #prompt-textarea (a ProseMirror DIV)
            el = self._page.query_selector(
                "#prompt-textarea, div.ProseMirror[contenteditable='true']"
            )
            return el is not None

        except Exception as e:
            logger.warning("Login check failed: %s", e)
            return False

    def login_interactive(self):
        """Open ChatGPT for manual login — waits for user to complete."""
        self._page.goto(CHATGPT_URL, timeout=30000)
        print("\n" + "=" * 60)
        print("🔐 LOG IN TO CHATGPT")
        print("=" * 60)
        print("  A Chrome window is open at chatgpt.com.")
        print("  Log in with your account.")
        print("  Press ENTER here when done...")
        print("=" * 60)
        input()

        if self.is_logged_in():
            logger.info("ChatGPT login confirmed ✅")
            return True
        else:
            logger.error("ChatGPT login not detected — try again")
            return False

    def new_chat(self, model: str = "") -> str:
        """Start a new ChatGPT conversation. Returns the chat URL."""
        self._page.goto(CHATGPT_URL, timeout=30000)
        time.sleep(5)

        # Dismiss any popups/modals
        self._dismiss_popups()

        # Wait for the ProseMirror input to be ready
        self._wait_for_input(timeout=30000)

        url = self._page.url
        logger.info("New ChatGPT conversation: %s", url)
        return url

    def send_message(self, message: str, timeout: int = 120) -> str:
        """
        Send a message to ChatGPT and wait for the full response.

        Args:
            message: The text to send.
            timeout: Max seconds to wait for the response.

        Returns:
            The response text from ChatGPT.
        """
        # Find the input area — #prompt-textarea is a ProseMirror DIV
        textarea = self._wait_for_input(timeout=20000)
        if not textarea:
            raise RuntimeError("ChatGPT input area not found")

        # Count existing assistant messages before sending
        prev_count = self._count_assistant_messages()

        # ProseMirror inputs need click + keyboard.type (not .fill())
        textarea.click()
        time.sleep(0.3)

        # Clear any existing content
        self._page.keyboard.press("Control+a")
        self._page.keyboard.press("Backspace")
        time.sleep(0.2)

        # Paste the entire message via clipboard to avoid mid-typing
        # submissions (keyboard.type sends Enter on newlines which
        # triggers ChatGPT's send).
        self._page.evaluate(
            "text => navigator.clipboard.writeText(text)",
            message,
        )
        self._page.keyboard.press("Control+v")
        time.sleep(1)

        # Verify content was pasted — fallback to JS insertion if clipboard failed
        current = textarea.inner_text().strip() if textarea else ""
        if len(current) < len(message) * 0.5:
            logger.warning("Clipboard paste may have failed (%d vs %d chars) — using JS insert", len(current), len(message))
            # Use execCommand insertText which works with ProseMirror
            self._page.evaluate("""(text) => {
                const el = document.querySelector('#prompt-textarea') ||
                           document.querySelector('div.ProseMirror[contenteditable="true"]');
                if (el) {
                    el.focus();
                    document.execCommand('selectAll', false, null);
                    document.execCommand('insertText', false, text);
                }
            }""", message)
            time.sleep(0.5)

        time.sleep(0.5)

        # Dismiss any popups that appeared during typing
        self._dismiss_popups()
        time.sleep(0.3)

        # Click send button with retry logic for overlay interception
        sent = False
        for attempt in range(5):
            self._dismiss_popups()
            time.sleep(0.3)

            send_btn = self._page.query_selector(
                'button[data-testid="send-button"], '
                'button[aria-label="Send prompt"], '
                'button[aria-label="Send"]'
            )
            try:
                if send_btn and send_btn.is_enabled():
                    send_btn.click(timeout=5000, force=True)
                    sent = True
                    break
            except Exception as e:
                logger.warning("Send click attempt %d failed: %s", attempt + 1, str(e)[:100])
                # Try pressing Ctrl+Enter as alternative
                try:
                    self._page.keyboard.press("Control+Enter")
                    sent = True
                    break
                except Exception:
                    pass
                time.sleep(2)

        if not sent:
            # Last resort: force Enter key
            logger.warning("All send button clicks failed — using Enter key")
            self._page.keyboard.press("Enter")

        logger.info("Message sent to ChatGPT (%d chars), waiting for response...", len(message))

        # Wait for a NEW assistant response to appear and finish streaming
        response = self._wait_for_response(prev_count, timeout)
        return response

    def _count_assistant_messages(self) -> int:
        """Count current assistant message blocks."""
        try:
            msgs = self._page.query_selector_all(
                '[data-message-author-role="assistant"], '
                'div.agent-turn, '
                'div.markdown'
            )
            return len(msgs)
        except Exception:
            return 0

    def _wait_for_response(self, prev_count: int, timeout: int) -> str:
        """Wait for ChatGPT to finish generating a response."""
        start = time.time()
        last_text = ""
        stable_count = 0

        while time.time() - start < timeout:
            time.sleep(2)

            # Check if the "stop generating" button is gone (response done)
            stop_btn = self._page.query_selector(
                'button[aria-label="Stop generating"], '
                'button[data-testid="stop-button"]'
            )

            # Get the latest assistant message text
            current_text = self._get_last_assistant_text()

            if current_text and current_text == last_text:
                stable_count += 1
                # Response is stable for 3 checks (6s) and stop button is gone
                if stable_count >= 3 and not stop_btn:
                    logger.info("ChatGPT response complete (%d chars)", len(current_text))
                    return current_text
            else:
                stable_count = 0
                last_text = current_text

            # Also check if stop button disappeared (faster detection)
            if not stop_btn and current_text and len(current_text) > 20:
                # Give one more check cycle to be sure
                time.sleep(2)
                final_text = self._get_last_assistant_text()
                if final_text == current_text:
                    logger.info("ChatGPT response complete (%d chars)", len(final_text))
                    return final_text

        logger.warning("ChatGPT response timed out after %ds", timeout)
        return last_text or ""

    def _get_last_assistant_text(self) -> str:
        """Extract the text of the last assistant message."""
        try:
            # Try multiple selectors for ChatGPT's response blocks
            selectors = [
                'div[data-message-author-role="assistant"] .markdown',
                'div[data-message-author-role="assistant"]',
                'div.agent-turn .markdown',
                'div.agent-turn',
            ]
            for sel in selectors:
                elements = self._page.query_selector_all(sel)
                if elements:
                    last = elements[-1]
                    text = last.inner_text()
                    if text and text.strip():
                        return text.strip()
            return ""
        except Exception as e:
            logger.debug("Error extracting assistant text: %s", e)
            return ""

    def send_followup(self, message: str, timeout: int = 120) -> str:
        """Send a follow-up message in the CURRENT conversation.

        Unlike send_message(), this does NOT open a new chat.
        It just types into the existing conversation and waits for a response.
        Use this to continue a multi-turn conversation.
        """
        textarea = self._wait_for_input(timeout=20000)
        if not textarea:
            raise RuntimeError("ChatGPT input area not found for follow-up")

        prev_count = self._count_assistant_messages()

        textarea.click()
        time.sleep(0.3)

        # Clear any existing content
        self._page.keyboard.press("Control+a")
        self._page.keyboard.press("Backspace")
        time.sleep(0.2)

        # Paste via clipboard
        self._page.evaluate(
            "text => navigator.clipboard.writeText(text)",
            message,
        )
        self._page.keyboard.press("Control+v")
        time.sleep(1)

        # Verify paste — fallback to JS insert
        current = textarea.inner_text().strip() if textarea else ""
        if len(current) < len(message) * 0.5:
            logger.warning("Clipboard paste may have failed — using JS insert")
            self._page.evaluate("""(text) => {
                const el = document.querySelector('#prompt-textarea') ||
                           document.querySelector('div.ProseMirror[contenteditable="true"]');
                if (el) {
                    el.focus();
                    document.execCommand('selectAll', false, null);
                    document.execCommand('insertText', false, text);
                }
            }""", message)
            time.sleep(0.5)

        time.sleep(0.5)
        self._dismiss_popups()
        time.sleep(0.3)

        # Click send button
        sent = False
        for attempt in range(5):
            self._dismiss_popups()
            time.sleep(0.3)
            send_btn = self._page.query_selector(
                'button[data-testid="send-button"], '
                'button[aria-label="Send prompt"], '
                'button[aria-label="Send"]'
            )
            try:
                if send_btn and send_btn.is_enabled():
                    send_btn.click(timeout=5000, force=True)
                    sent = True
                    break
            except Exception as e:
                logger.warning("Follow-up send attempt %d failed: %s", attempt + 1, str(e)[:100])
                try:
                    self._page.keyboard.press("Control+Enter")
                    sent = True
                    break
                except Exception:
                    pass
                time.sleep(2)

        if not sent:
            logger.warning("All send button clicks failed — using Enter key")
            self._page.keyboard.press("Enter")

        logger.info("Follow-up sent (%d chars), waiting for response...", len(message))
        return self._wait_for_response(prev_count, timeout)

    def get_chat_url(self) -> str:
        """Return the current conversation URL.

        Polls for up to 10s for ChatGPT to update the URL from
        the base 'chatgpt.com/' to a conversation-specific URL.
        """
        for _ in range(10):
            url = self._page.url
            # A real conversation URL contains /c/ or a UUID-like path
            if url and url != CHATGPT_URL and url != f"{CHATGPT_URL}/" and "/c/" in url:
                return url
            time.sleep(1)
        # Return whatever we have
        return self._page.url
