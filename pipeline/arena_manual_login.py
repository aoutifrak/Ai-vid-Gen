#!/usr/bin/env python3
"""
arena_manual_login.py - Manual login helper to capture Arena.ai authentication cookies.

Usage:
    python pipeline/arena_manual_login.py

This script:
1. Opens a browser to Arena.ai
2. Waits for you to log in manually
3. Captures and saves your authentication cookies
"""

import json
import sys
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from pipeline.config import PROJECT_ROOT
from pipeline.arena_scraper_tool import ArenaScraperTool
from pipeline.arena_account_manager import ArenaAccountManager


def main():
    print("=" * 60)
    print("Arena.ai Manual Login - Cookie Capture Tool")
    print("=" * 60)
    print()

    # Initialize
    creds_dir = PROJECT_ROOT / "credentials"
    manager = ArenaAccountManager(credentials_dir=creds_dir)
    tool = ArenaScraperTool(headless=False)

    try:
        print("[1/5] Starting browser...")
        tool.start_browser()

        print("[2/5] Navigating to Arena.ai...")
        tool._page.goto("https://arena.ai", wait_until="domcontentloaded", timeout=60000)

        # Handle Cloudflare if present
        tool._handle_cloudflare(timeout=60)
        tool._handle_cookie_consent()

        print()
        print("=" * 60)
        print("MANUAL STEP REQUIRED")
        print("=" * 60)
        print()
        print("Options:")
        print("  1. Log in manually in the browser")
        print("  2. Paste a verification link here")
        print()
        choice = input("Enter choice (1 or 2), or paste verification link: ").strip()

        if choice.startswith("http"):
            # User pasted a verification link
            print()
            print(f"[*] Opening verification link...")
            tool._page.goto(choice, wait_until="domcontentloaded", timeout=60000)

            import time
            print("[*] Waiting for login to complete...")
            for i in range(15):
                time.sleep(2)
                if tool._is_logged_in():
                    print(f"    Login completed after {(i+1)*2}s")
                    break
            else:
                print("    Login may not have completed automatically")
                input(">>> Press Enter when you are logged in... ")
        elif choice == "2":
            print()
            link = input("Paste verification link: ").strip()
            if link:
                print(f"[*] Opening verification link...")
                tool._page.goto(link, wait_until="domcontentloaded", timeout=60000)

                import time
                print("[*] Waiting for login to complete...")
                for i in range(15):
                    time.sleep(2)
                    if tool._is_logged_in():
                        print(f"    Login completed after {(i+1)*2}s")
                        break
                else:
                    print("    Login may not have completed automatically")
                    input(">>> Press Enter when you are logged in... ")
        else:
            # Manual login
            print()
            print("The browser is now open at Arena.ai.")
            print("Please log in manually using your preferred method:")
            print("  - Google login")
            print("  - Email/password")
            print("  - Any other method")
            print()
            print("After you are logged in and can see the main page,")
            print("come back here and press Enter.")
            print()
            input(">>> Press Enter when you are logged in... ")

        print()
        print("[3/5] Checking login status...")

        # Detect page state
        state = tool._detect_page_state()
        print(f"    Page state: {state.state.name}")
        print(f"    URL: {state.url}")

        if not tool._is_logged_in():
            print()
            print("WARNING: You don't appear to be logged in.")
            print("The page still shows login UI elements.")
            response = input("Continue anyway? (y/n): ").strip().lower()
            if response != 'y':
                print("Aborted.")
                return

        print("[4/5] Capturing cookies...")
        cookies = tool.get_auth_cookies()
        print(f"    Captured {len(cookies)} cookies")

        # Filter for important cookies
        auth_cookie_names = {
            "__Secure-next-auth.session-token",
            "next-auth.session-token",
            "__Host-next-auth.csrf-token",
            "next-auth.csrf-token",
            "__Secure-next-auth.callback-url",
            "next-auth.callback-url",
            "arena_session",
            "arena_user",
            "cf_clearance",
            "__cf_bm",
        }

        important_cookies = [c for c in cookies if c.get("name") in auth_cookie_names]
        other_cookies = [c for c in cookies if c.get("name") not in auth_cookie_names]

        print(f"    Important auth cookies: {len(important_cookies)}")
        for c in important_cookies:
            print(f"      - {c['name']}: {c['value'][:30]}...")

        if not any(c.get("name", "").endswith("session-token") for c in cookies):
            print()
            print("WARNING: No session token found in cookies.")
            print("You may not be fully logged in. Try logging in again.")
            response = input("Save cookies anyway? (y/n): ").strip().lower()
            if response != 'y':
                print("Aborted.")
                return

        print("[5/5] Saving cookies...")

        # Generate account name
        account_name = manager.next_auto_name("arena_manual")

        # Save to account manager
        if manager.add_account(account_name, cookies):
            print(f"    Saved as account: {account_name}")
            print()
            print("=" * 60)
            print("SUCCESS!")
            print("=" * 60)
            print(f"Cookies saved to: {creds_dir / 'arena_accounts.json'}")
            print(f"Account name: {account_name}")
            print()
            print("You can now run the pipeline with:")
            print("    python main.py --backend arena")
        else:
            print("    Failed to save cookies to account manager.")

            # Fallback: save raw JSON
            backup_path = creds_dir / f"{account_name}_cookies.json"
            backup_path.write_text(json.dumps(cookies, indent=2))
            print(f"    Raw cookies saved to: {backup_path}")

    except KeyboardInterrupt:
        print("\nAborted by user.")
    except Exception as e:
        print(f"\nError: {e}")
        tool._save_debug_snapshot("manual_login_error", error=e)
    finally:
        print()
        print("Closing browser...")
        tool.stop_browser()


if __name__ == "__main__":
    main()
