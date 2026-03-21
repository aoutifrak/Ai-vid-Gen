#!/usr/bin/env python3
"""
grab_cookies.py - Save Grok/X cookies from Chrome using browser_cookie3.

Run this after you've logged into grok.com in Chrome.
"""

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent
sys.path.insert(0, str(PROJECT_ROOT))

from pipeline.account_manager import AccountManager, AUTH_COOKIE_NAMES

def main():
    account_name = sys.argv[1] if len(sys.argv) > 1 else None

    account_mgr = AccountManager(PROJECT_ROOT / "credentials")

    if not account_name:
        account_name = account_mgr.next_auto_name("grok_auto")

    print(f"\n   Grabbing cookies for account: {account_name}")

    try:
        import browser_cookie3
    except ImportError:
        print("   ERROR: browser_cookie3 not installed")
        print("   Run: pip install browser_cookie3")
        return 1

    all_cookies = []

    # Get cookies from Chrome for grok.com and x.com domains
    for domain in [".grok.com", ".x.com", ".twitter.com"]:
        try:
            cj = browser_cookie3.chrome(domain_name=domain)
            for c in list(cj):
                all_cookies.append({
                    "name": c.name,
                    "value": c.value,
                    "domain": c.domain,
                    "path": c.path or "/",
                    "sameSite": "None",
                    "secure": getattr(c, "secure", True),
                    **({"expires": c.expires} if c.expires else {}),
                })
        except Exception as e:
            print(f"   Warning: Could not get cookies for {domain}: {e}")

    if not all_cookies:
        print("   ERROR: No cookies found. Make sure you're logged in to grok.com in Chrome.")
        return 1

    print(f"   Found {len(all_cookies)} total cookies")

    # Save all cookies to file
    cookies_file = PROJECT_ROOT / "credentials" / f"{account_name}_cookies.json"
    cookies_file.write_text(json.dumps(all_cookies, indent=2))
    print(f"   Saved to: {cookies_file}")

    # Add to account manager (filters to auth cookies only)
    auth_only = [c for c in all_cookies if c.get("name") in AUTH_COOKIE_NAMES]
    if auth_only:
        success = account_mgr.add_account(account_name, all_cookies)
        if success:
            print(f"   Added to account manager as '{account_name}' ({len(auth_only)} auth cookies)")
    else:
        print(f"   Note: No Grok-specific auth cookies found")
        print(f"   (Full cookies saved to {cookies_file})")

    print("\n   Done!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
