#!/usr/bin/env python3
"""
grok_manual_login.py - Manual login helper to capture Grok authentication cookies.

Usage:
    python pipeline/grok_manual_login.py

This script:
1. Opens a browser to Grok
2. Waits for you to log in manually (or visit verification link)
3. Captures and saves your authentication cookies
"""

import json
import sys
import time
from pathlib import Path

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from pipeline.config import PROJECT_ROOT
from pipeline.chrome_video_generator import ChromeVideoGenerator
from pipeline.account_manager import AccountManager


def main():
    print("=" * 60)
    print("Grok Manual Login - Cookie Capture Tool")
    print("=" * 60)
    print()

    # Initialize
    creds_dir = PROJECT_ROOT / "credentials"
    creds_dir.mkdir(exist_ok=True)
    manager = AccountManager(credentials_dir=creds_dir)
    generator = ChromeVideoGenerator(headless=False)

    try:
        print("[1/5] Starting browser...")
        generator.start_browser()

        print("[2/5] Navigating to Grok...")
        generator._page.goto("https://grok.com", wait_until="domcontentloaded", timeout=60000)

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
            generator._page.goto(choice, wait_until="domcontentloaded", timeout=60000)

            print("[*] Waiting for login to complete...")
            for i in range(15):
                time.sleep(2)
                # Check if logged in by visiting /imagine
                try:
                    generator._page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=45000)
                    time.sleep(1)
                    editable = generator._page.query_selector('[contenteditable="true"]')
                    if editable and editable.is_visible():
                        print(f"    Login completed after {(i+1)*2}s")
                        break
                except Exception:
                    pass
            else:
                print("    Login may not have completed automatically")
                input(">>> Press Enter when you are logged in... ")
        elif choice == "2":
            print()
            link = input("Paste verification link: ").strip()
            if link:
                print(f"[*] Opening verification link...")
                generator._page.goto(link, wait_until="domcontentloaded", timeout=60000)

                print("[*] Waiting for login to complete...")
                for i in range(15):
                    time.sleep(2)
                    # Check if logged in by visiting /imagine
                    try:
                        generator._page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=45000)
                        time.sleep(1)
                        editable = generator._page.query_selector('[contenteditable="true"]')
                        if editable and editable.is_visible():
                            print(f"    Login completed after {(i+1)*2}s")
                            break
                    except Exception:
                        pass
                else:
                    print("    Login may not have completed automatically")
                    input(">>> Press Enter when you are logged in... ")
        else:
            # Manual login
            print()
            print("The browser is now open at Grok.")
            print("Please log in manually using your preferred method:")
            print("  - Email/password")
            print("  - Google login")
            print("  - Any other method")
            print()
            print("After you are logged in and can see the main Grok page,")
            print("come back here and press Enter.")
            print()
            input(">>> Press Enter when you are logged in... ")

        print()
        print("[3/5] Checking login status...")

        # Check if logged in by visiting /imagine
        try:
            generator._page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=45000)
            time.sleep(2)
            editable = generator._page.query_selector('[contenteditable="true"]')
            is_logged_in = editable and editable.is_visible()
        except Exception:
            is_logged_in = False

        if not is_logged_in:
            body_text = ""
            try:
                body_text = (generator._page.inner_text("body") or "")[:1000].lower()
            except Exception:
                pass
            is_logged_in = "log in" not in body_text and "sign in" not in body_text

        print(f"    Logged in: {is_logged_in}")
        print(f"    URL: {generator._page.url}")

        if not is_logged_in:
            print()
            print("WARNING: You don't appear to be logged in.")
            response = input("Continue anyway? (y/n): ").strip().lower()
            if response != 'y':
                print("Aborted.")
                return

        print("[4/5] Capturing cookies...")
        cookies = generator.get_auth_cookies()
        print(f"    Captured {len(cookies)} cookies")

        # Filter for important cookies
        auth_cookie_names = {
            "sso",
            "sso_rw",
            "_ga",
            "ct0",
            "auth_token",
            "guest_id",
            "__cf_bm",
            "cf_clearance",
        }

        important_cookies = [c for c in cookies if c.get("name") in auth_cookie_names]
        other_cookies = [c for c in cookies if c.get("name") not in auth_cookie_names]

        print(f"    Important auth cookies: {len(important_cookies)}")
        for c in important_cookies:
            val = c.get('value', '')[:30]
            print(f"      - {c['name']}: {val}...")

        if not cookies:
            print()
            print("WARNING: No cookies captured.")
            response = input("Save empty cookies anyway? (y/n): ").strip().lower()
            if response != 'y':
                print("Aborted.")
                return

        print("[5/5] Saving cookies...")

        # Generate account name
        account_name = manager.next_auto_name("grok_manual")

        # Save to account manager
        if manager.add_account(account_name, cookies):
            print(f"    Saved as account: {account_name}")
            print()
            print("=" * 60)
            print("SUCCESS!")
            print("=" * 60)
            print(f"Cookies saved to: {creds_dir / 'grok_accounts.json'}")
            print(f"Account name: {account_name}")
            print()
            print("You can now run the pipeline with:")
            print("    python main.py")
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
        import traceback
        traceback.print_exc()
    finally:
        print()
        print("Closing browser...")
        generator.stop_browser()


if __name__ == "__main__":
    main()
