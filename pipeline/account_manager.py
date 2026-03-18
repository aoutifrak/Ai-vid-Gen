"""
account_manager.py — Multi-account management for Grok rate-limit rotation.

Stores multiple Grok account cookies in credentials/accounts.json.
On rate limit, the pipeline switches to the next available account.

Usage:
    python main.py --add-account my_alt1     # Save current Chrome cookies as "my_alt1"
    python main.py --list-accounts            # Show all saved accounts
    python main.py --fresh                    # Pipeline auto-rotates on rate limit
"""

import json
import time
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Cookie names we care about for Grok auth
AUTH_COOKIE_NAMES = {
    "sso", "sso-rw", "x-userid",           # legacy auth
    "x-anonuserid", "x-challenge",          # newer auth
    "x-signature", "cf_clearance",          # cloudflare / challenge
}

# Cooldown period after a rate limit (seconds)
RATE_LIMIT_COOLDOWN = 600  # 10 minutes


class Account:
    """A single Grok account with stored cookies."""

    def __init__(self, name: str, cookies: list[dict], added_at: str = "",
                 last_used: str = "", rate_limited_at: str = ""):
        self.name = name
        self.cookies = cookies  # list of Playwright cookie dicts
        self.added_at = added_at or time.strftime("%Y-%m-%dT%H:%M:%S")
        self.last_used = last_used
        self.rate_limited_at = rate_limited_at

    def is_on_cooldown(self) -> bool:
        """Check if this account was recently rate-limited."""
        if not self.rate_limited_at:
            return False
        try:
            rl_time = time.mktime(time.strptime(self.rate_limited_at, "%Y-%m-%dT%H:%M:%S"))
            return (time.time() - rl_time) < RATE_LIMIT_COOLDOWN
        except (ValueError, OverflowError):
            return False

    def cooldown_remaining(self) -> int:
        """Seconds remaining on cooldown, 0 if not on cooldown."""
        if not self.rate_limited_at:
            return 0
        try:
            rl_time = time.mktime(time.strptime(self.rate_limited_at, "%Y-%m-%dT%H:%M:%S"))
            remaining = RATE_LIMIT_COOLDOWN - (time.time() - rl_time)
            return max(0, int(remaining))
        except (ValueError, OverflowError):
            return 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "cookies": self.cookies,
            "added_at": self.added_at,
            "last_used": self.last_used,
            "rate_limited_at": self.rate_limited_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Account":
        return cls(
            name=data["name"],
            cookies=data.get("cookies", []),
            added_at=data.get("added_at", ""),
            last_used=data.get("last_used", ""),
            rate_limited_at=data.get("rate_limited_at", ""),
        )


class AccountManager:
    """
    Manages multiple Grok accounts for rate-limit rotation.

    Accounts are stored in credentials/accounts.json.
    Each account holds its Playwright-format cookies.
    """

    def __init__(self, credentials_dir: Path):
        self._creds_dir = credentials_dir
        self._creds_dir.mkdir(parents=True, exist_ok=True)
        self._accounts_file = self._creds_dir / "accounts.json"
        self._accounts: list[Account] = []
        self._current_index: int = 0
        self._load()

    # ── Persistence ──────────────────────────────────────────────

    def _load(self):
        """Load accounts from disk."""
        if not self._accounts_file.exists():
            self._accounts = []
            return
        try:
            data = json.loads(self._accounts_file.read_text())
            self._accounts = [Account.from_dict(a) for a in data.get("accounts", [])]
            self._current_index = data.get("current_index", 0)
            if self._current_index >= len(self._accounts):
                self._current_index = 0
            logger.info("Loaded %d accounts from %s", len(self._accounts), self._accounts_file)
        except Exception as e:
            logger.error("Failed to load accounts: %s", e)
            self._accounts = []

    def _save(self):
        """Persist accounts to disk."""
        data = {
            "accounts": [a.to_dict() for a in self._accounts],
            "current_index": self._current_index,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._accounts_file.write_text(json.dumps(data, indent=2))

    # ── Account CRUD ─────────────────────────────────────────────

    def add_account(self, name: str, cookies: list[dict]) -> bool:
        """
        Add or update an account with the given cookies.

        Args:
            name: Human-readable account name (e.g., "main", "alt1").
            cookies: List of Playwright cookie dicts with name, value, domain, etc.
        Returns:
            True on success.
        """
        # Filter only auth cookies
        auth_cookies = [c for c in cookies if c.get("name") in AUTH_COOKIE_NAMES]
        if not auth_cookies:
            logger.error("No auth cookies found to save for account '%s'", name)
            return False

        # Check if account already exists → update
        for acc in self._accounts:
            if acc.name == name:
                acc.cookies = auth_cookies
                acc.added_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                acc.rate_limited_at = ""  # reset cooldown on re-add
                self._save()
                logger.info("Updated account '%s' with %d cookies", name, len(auth_cookies))
                return True

        # New account
        account = Account(name=name, cookies=auth_cookies)
        self._accounts.append(account)
        self._save()
        logger.info("Added account '%s' with %d cookies", name, len(auth_cookies))
        return True

    def add_account_from_chrome(self, name: str) -> bool:
        """
        Extract cookies from Chrome via browser_cookie3 and save as account.

        The user should be logged in to grok.com in Chrome before calling this.
        """
        try:
            import browser_cookie3
            cj = browser_cookie3.chrome(domain_name=".grok.com")

            pw_cookies = []
            for c in list(cj):
                if c.name not in AUTH_COOKIE_NAMES:
                    continue
                cookie = {
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path or "/",
                    "sameSite": "None",
                }
                if c.expires:
                    cookie["expires"] = c.expires
                if c.secure:
                    cookie["secure"] = True
                pw_cookies.append(cookie)

            if not pw_cookies:
                logger.error("No grok.com auth cookies found in Chrome for account '%s'", name)
                print("   ❌  No grok.com auth cookies in Chrome.")
                print("   Log in to https://grok.com in Chrome first, then retry.")
                return False

            success = self.add_account(name, pw_cookies)
            if success:
                print(f"   ✅  Saved account '{name}' with {len(pw_cookies)} cookies")
            return success

        except Exception as e:
            logger.error("Failed to extract cookies from Chrome: %s", e)
            print(f"   ❌  Error extracting cookies: {e}")
            return False

    def add_account_interactive(self, name: str, project_root: Path) -> bool:
        """
        Open Chrome to grok.com, let the user log in, then extract and
        save cookies for the named account.

        This launches a visible Chrome via CDP, navigates to grok.com,
        waits for the user to log in and press Enter, then grabs the
        cookies from the live browser context.
        """
        import os
        import signal
        import subprocess

        CHROME_PATHS = [
            "/usr/bin/google-chrome",
            "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
        ]
        CDP_PORT = 9222

        # Find Chrome
        chrome = None
        for p in CHROME_PATHS:
            if os.path.isfile(p):
                chrome = p
                break
        if not chrome:
            print("   ❌  Chrome/Chromium not found.")
            return False

        # Use a temporary profile so it doesn't conflict with the pipeline's CDP profile
        acct_profile_dir = project_root / "credentials" / f"chrome_account_{name}"
        acct_profile_dir.mkdir(parents=True, exist_ok=True)

        # Kill any existing CDP Chrome
        try:
            result = subprocess.run(
                ["pgrep", "-f", f"remote-debugging-port={CDP_PORT}"],
                capture_output=True, text=True,
            )
            for pid_str in result.stdout.strip().split("\n"):
                if pid_str.strip():
                    try:
                        os.kill(int(pid_str.strip()), signal.SIGKILL)
                    except (ProcessLookupError, ValueError):
                        pass
            if result.stdout.strip():
                time.sleep(2)
        except Exception:
            pass

        # Remove stale lock
        lock = acct_profile_dir / "SingletonLock"
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass

        if not os.environ.get("DISPLAY"):
            os.environ["DISPLAY"] = ":0.0"

        # Launch Chrome visible (no headless) pointing to grok.com
        cmd = [
            chrome,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={acct_profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-popup-blocking",
            "https://grok.com",
        ]

        print(f"\n   🌐  Opening Chrome → grok.com")
        print(f"   Log in with the account you want to save as '{name}'.")
        print(f"   After you see the Grok page loaded & logged in,")
        print(f"   come back here and press ENTER.\n")

        chrome_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait for CDP to be ready
        import urllib.request
        cdp_ready = False
        for _ in range(30):
            time.sleep(1)
            try:
                resp = urllib.request.urlopen(
                    f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2
                )
                data = resp.read().decode()
                if "webSocketDebuggerUrl" in data:
                    cdp_ready = True
                    break
            except Exception:
                pass

        if not cdp_ready:
            print("   ❌  Chrome didn't start properly.")
            chrome_proc.kill()
            return False

        # Wait for user to log in and press Enter
        try:
            input("   ✋  Press ENTER after you've logged in to Grok... ")
        except (KeyboardInterrupt, EOFError):
            print("\n   Cancelled.")
            chrome_proc.terminate()
            return False

        # Connect via Playwright and extract cookies
        pw_cookies = []
        try:
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            browser = pw.chromium.connect_over_cdp(
                f"http://127.0.0.1:{CDP_PORT}"
            )

            # Get cookies from all contexts
            for ctx in browser.contexts:
                all_cookies = ctx.cookies(["https://grok.com"])
                for c in all_cookies:
                    if c.get("name") in AUTH_COOKIE_NAMES:
                        pw_cookies.append({
                            "name": c["name"],
                            "value": c["value"],
                            "domain": c.get("domain", ".grok.com"),
                            "path": c.get("path", "/"),
                            "sameSite": c.get("sameSite", "None"),
                            "secure": c.get("secure", True),
                            **({"expires": c["expires"]} if c.get("expires") else {}),
                        })

            browser.close()
            pw.stop()
        except Exception as e:
            logger.error("Failed to extract cookies from browser: %s", e)
            print(f"   ❌  Error reading cookies: {e}")

        # Shut down Chrome
        try:
            chrome_proc.terminate()
            chrome_proc.wait(timeout=5)
        except Exception:
            try:
                chrome_proc.kill()
            except Exception:
                pass

        if not pw_cookies:
            print("   ❌  No auth cookies found. Make sure you logged in to grok.com.")
            return False

        # Save
        success = self.add_account(name, pw_cookies)
        if success:
            print(f"   ✅  Saved account '{name}' with {len(pw_cookies)} cookies")
        return success

    def remove_account(self, name: str) -> bool:
        """Remove an account by name."""
        before = len(self._accounts)
        self._accounts = [a for a in self._accounts if a.name != name]
        if len(self._accounts) < before:
            if self._current_index >= len(self._accounts):
                self._current_index = 0
            self._save()
            logger.info("Removed account '%s'", name)
            return True
        return False

    def list_accounts(self) -> list[Account]:
        """Return all accounts."""
        return list(self._accounts)

    def account_count(self) -> int:
        return len(self._accounts)

    def has_account(self, name: str) -> bool:
        """Return True if an account name already exists."""
        return any(acc.name == name for acc in self._accounts)

    def next_auto_name(self, prefix: str = "grok_auto") -> str:
        """Generate a unique account name using an incrementing suffix."""
        idx = 1
        while True:
            candidate = f"{prefix}_{idx:03d}"
            if not self.has_account(candidate):
                return candidate
            idx += 1

    def add_account_from_context(self, name: str, context) -> bool:
        """Save auth cookies from a Playwright browser context."""
        try:
            all_cookies = context.cookies(["https://grok.com"])
        except Exception as e:
            logger.error("Failed to read cookies from context: %s", e)
            return False

        pw_cookies = []
        for c in all_cookies:
            if c.get("name") not in AUTH_COOKIE_NAMES:
                continue
            cookie = {
                "name": c.get("name", ""),
                "value": c.get("value", ""),
                "domain": c.get("domain", ".grok.com"),
                "path": c.get("path", "/"),
                "sameSite": c.get("sameSite", "None"),
                "secure": c.get("secure", True),
            }
            if c.get("expires"):
                cookie["expires"] = c["expires"]
            pw_cookies.append(cookie)

        if not pw_cookies:
            logger.error("No auth cookies found in context for account '%s'", name)
            return False

        return self.add_account(name, pw_cookies)

    # ── Rotation ─────────────────────────────────────────────────

    def get_current_account(self) -> Optional[Account]:
        """Get the currently active account."""
        if not self._accounts:
            return None
        if self._current_index >= len(self._accounts):
            self._current_index = 0
        return self._accounts[self._current_index]

    def get_current_cookies(self) -> list[dict]:
        """Get cookies for the current account."""
        acc = self.get_current_account()
        if acc:
            return acc.cookies
        return []

    def mark_rate_limited(self) -> bool:
        """
        Mark the current account as rate-limited and rotate to next.

        Returns True if there's another account available, False if
        all accounts are on cooldown.
        """
        if not self._accounts:
            return False

        current = self.get_current_account()
        if current:
            current.rate_limited_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            logger.warning("Account '%s' marked as rate-limited", current.name)

        # Try to find next available account
        return self._rotate_to_next()

    def _rotate_to_next(self) -> bool:
        """
        Switch to the next available account (not on cooldown).

        Returns True if an available account was found.
        """
        if not self._accounts:
            return False

        start_idx = self._current_index
        total = len(self._accounts)

        for i in range(1, total + 1):
            candidate_idx = (start_idx + i) % total
            candidate = self._accounts[candidate_idx]
            if not candidate.is_on_cooldown():
                self._current_index = candidate_idx
                candidate.last_used = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save()
                logger.info(
                    "Rotated to account '%s' (%d/%d)",
                    candidate.name, candidate_idx + 1, total,
                )
                return True

        # All accounts on cooldown — find the one with shortest cooldown
        min_remaining = float("inf")
        best_idx = 0
        for i, acc in enumerate(self._accounts):
            r = acc.cooldown_remaining()
            if r < min_remaining:
                min_remaining = r
                best_idx = i

        if min_remaining > 0:
            logger.warning(
                "All %d accounts on cooldown. Shortest wait: %ds (account '%s')",
                total, min_remaining, self._accounts[best_idx].name,
            )
        self._current_index = best_idx
        self._save()
        return False

    def wait_for_available_account(self) -> Optional[Account]:
        """
        Block until an account becomes available (cooldown expires).

        Returns the available account, or None if no accounts exist.
        """
        if not self._accounts:
            return None

        # First check if any account is already available
        for i, acc in enumerate(self._accounts):
            if not acc.is_on_cooldown():
                self._current_index = i
                acc.last_used = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save()
                return acc

        # Wait for the shortest cooldown
        min_remaining = min(acc.cooldown_remaining() for acc in self._accounts)
        if min_remaining > 0:
            logger.info(
                "All accounts on cooldown. Waiting %ds for next available...",
                min_remaining,
            )
            print(f"   ⏳  All accounts rate-limited. Waiting {min_remaining}s...")
            time.sleep(min_remaining + 2)  # small buffer

        # After waiting, find the available account
        for i, acc in enumerate(self._accounts):
            if not acc.is_on_cooldown():
                self._current_index = i
                acc.last_used = time.strftime("%Y-%m-%dT%H:%M:%S")
                self._save()
                return acc

        # Should not happen, but return first account as fallback
        self._current_index = 0
        return self._accounts[0]

    # ── Display ──────────────────────────────────────────────────

    def print_accounts(self):
        """Pretty-print all accounts."""
        if not self._accounts:
            print("\n   No accounts saved.")
            print("   Add one with: python main.py --add-account <name>")
            return

        current = self.get_current_account()
        print(f"\n   📋 Saved accounts ({len(self._accounts)}):\n")
        for i, acc in enumerate(self._accounts):
            marker = " 👉" if acc == current else "   "
            status = "✅ ready"
            if acc.is_on_cooldown():
                remaining = acc.cooldown_remaining()
                status = f"⏳ cooldown ({remaining}s left)"
            cookies_count = len(acc.cookies)
            print(f"   {marker} [{i + 1}] {acc.name}")
            print(f"         Cookies: {cookies_count} | Status: {status}")
            print(f"         Added: {acc.added_at}")
            if acc.last_used:
                print(f"         Last used: {acc.last_used}")
            if acc.rate_limited_at:
                print(f"         Rate limited: {acc.rate_limited_at}")
            print()
