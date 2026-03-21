#!/usr/bin/env python3
"""
save_grok_cookies.py - Login to Arena AI and save cookies after email verification.

Usage:
    python save_grok_cookies.py [account_name]

Opens Chrome with CDP, navigates to arena.ai for login.
After you login, press Enter to save the cookies.
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

CDP_PORT = 9223  # Different port to avoid conflicts
PROJECT_ROOT = Path(__file__).parent

# Cookies we persist once login is verified
ARENA_AUTH_COOKIES = {
    "arena-auth-prod-v1",
    "arena-auth-prod-v1-code-verifier",
}

# Cookie(s) that indicate an authenticated Arena session
ARENA_REQUIRED_LOGIN_COOKIES = {
    "arena-auth-prod-v1",
}

# Non-auth cookies that may still be useful to keep with auth cookies
ARENA_AUX_COOKIES = {
    "cf_clearance",
    "__cf_bm",
    "user_country_code",
}


def get_next_arena_name(accounts_file: Path) -> str:
    """Get next available arena account name."""
    if not accounts_file.exists():
        return "arena_verified_001"

    data = json.loads(accounts_file.read_text())
    existing = {a["name"] for a in data.get("accounts", [])}

    idx = 1
    while True:
        name = f"arena_verified_{idx:03d}"
        if name not in existing:
            return name
        idx += 1


def save_arena_account(accounts_file: Path, name: str, cookies: list) -> bool:
    """Save cookies to arena_accounts.json."""
    # Require a real authenticated cookie before saving.
    if not any(c.get("name") in ARENA_REQUIRED_LOGIN_COOKIES and c.get("value") for c in cookies):
        return False

    # Persist auth cookies plus a few useful auxiliary cookies.
    allowed_cookie_names = ARENA_AUTH_COOKIES | ARENA_AUX_COOKIES
    auth_cookies = [c for c in cookies if c.get("name") in allowed_cookie_names]

    if not auth_cookies:
        return False

    # Load existing accounts
    if accounts_file.exists():
        data = json.loads(accounts_file.read_text())
    else:
        data = {"accounts": [], "current_index": 0}

    # Check if account exists
    for acc in data["accounts"]:
        if acc["name"] == name:
            acc["cookies"] = auth_cookies
            acc["added_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            acc["rate_limited_at"] = ""
            accounts_file.write_text(json.dumps(data, indent=2))
            return True

    # Add new account
    data["accounts"].append({
        "name": name,
        "cookies": auth_cookies,
        "added_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "last_used": "",
        "rate_limited_at": "",
    })
    data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    accounts_file.write_text(json.dumps(data, indent=2))
    return True


def main():
    account_name = sys.argv[1] if len(sys.argv) > 1 else None
    accounts_file = PROJECT_ROOT / "credentials" / "arena_accounts.json"

    if not account_name:
        account_name = get_next_arena_name(accounts_file)

    print(f"\n   Account name: {account_name}")

    # Kill any existing CDP on this port
    try:
        result = subprocess.run(["lsof", "-ti", f":{CDP_PORT}"], capture_output=True, text=True, timeout=5)
        for pid in result.stdout.strip().split("\n"):
            pid = pid.strip()
            if pid and pid.isdigit():
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except Exception:
                    pass
        if result.stdout.strip():
            time.sleep(2)
    except Exception:
        pass

    # Profile directory for this session
    profile_dir = PROJECT_ROOT / "credentials" / "chrome_arena_login"
    profile_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale locks
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = profile_dir / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass

    # Find Chrome
    chrome_paths = [
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    chrome = None
    for p in chrome_paths:
        if os.path.isfile(p):
            chrome = p
            break

    if not chrome:
        print("   ERROR: Chrome/Chromium not found")
        return 1

    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0.0"

    # Launch visible Chrome
    cmd = [
        chrome,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--disable-infobars",
        "--window-size=1280,900",
        "https://arena.ai",
    ]

    print(f"\n   Opening Chrome -> Arena AI...")
    print(f"   1. Click the verification link in your email")
    print(f"   2. Complete the login/signup process")
    print(f"   3. After you see the Arena AI interface, come back here")
    print(f"   4. Press ENTER to save the cookies\n")

    chrome_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait for CDP to be ready
    import urllib.request
    cdp_ready = False
    for i in range(30):
        time.sleep(1)
        try:
            resp = urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2)
            if "webSocketDebuggerUrl" in resp.read().decode():
                cdp_ready = True
                break
        except Exception:
            pass

    if not cdp_ready:
        print("   ERROR: Chrome didn't start properly")
        chrome_proc.kill()
        return 1

    print(f"   Chrome ready (CDP port {CDP_PORT})")

    # Wait for user to login
    try:
        input("   Press ENTER after you've logged in to Arena AI... ")
    except (KeyboardInterrupt, EOFError):
        print("\n   Cancelled.")
        chrome_proc.terminate()
        return 1

    # Connect via Playwright and extract cookies
    pw_cookies = []
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")

        # Get cookies from all contexts for arena.ai
        for ctx in browser.contexts:
            all_cookies = ctx.cookies(["https://arena.ai"])
            for c in all_cookies:
                pw_cookies.append({
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", ""),
                    "path": c.get("path", "/"),
                    "expires": c.get("expires", -1),
                    "httpOnly": c.get("httpOnly", False),
                    "secure": c.get("secure", True),
                    "sameSite": c.get("sameSite", "Lax"),
                    **({"partitionKey": c["partitionKey"]} if c.get("partitionKey") else {}),
                })

        browser.close()
        pw.stop()
    except Exception as e:
        print(f"   ERROR reading cookies: {e}")

    # Shutdown Chrome
    try:
        chrome_proc.terminate()
        chrome_proc.wait(timeout=5)
    except Exception:
        try:
            chrome_proc.kill()
        except Exception:
            pass

    if not pw_cookies:
        print("   ERROR: No cookies found. Make sure you logged in to Arena AI.")
        return 1

    print(f"\n   Found {len(pw_cookies)} cookies")

    # Check for required login cookie(s)
    has_auth = any(
        c.get("name") in ARENA_REQUIRED_LOGIN_COOKIES and c.get("value")
        for c in pw_cookies
    )
    if not has_auth:
        print("   ERROR: Login not detected (missing arena-auth-prod-v1 cookie)")
        print("   Please complete Arena login fully, then run this script again.")
        return 1

    # Save to arena_accounts.json
    success = save_arena_account(accounts_file, account_name, pw_cookies)
    if success:
        auth_count = len([c for c in pw_cookies if c["name"] in (ARENA_AUTH_COOKIES | ARENA_AUX_COOKIES)])
        print(f"   Saved account '{account_name}' with {auth_count} auth cookies")
        print(f"   File: {accounts_file}")
    else:
        print(f"   ERROR: No valid Arena login cookies found")
        return 1

    print("\n   Done!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
