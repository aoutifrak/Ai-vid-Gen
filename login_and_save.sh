#!/bin/bash
# login_and_save.sh - Open Chrome for Arena AI login, then save cookies

CDP_PORT=9223
PROFILE_DIR="/home/aoutifra/Desktop/yt/credentials/chrome_arena_profile/arena_default"

# Kill existing CDP
pkill -f "remote-debugging-port=$CDP_PORT" 2>/dev/null
sleep 1

# Clean locks
rm -f "$PROFILE_DIR/SingletonLock" "$PROFILE_DIR/SingletonCookie" "$PROFILE_DIR/SingletonSocket" 2>/dev/null

echo ""
echo "Launching Chrome -> Arena AI"
echo "1. Visit your verification link in the browser"
echo "2. Complete the login process"
echo "3. When done, press ENTER here to save cookies"
echo ""

# Launch Chrome
DISPLAY=:0.0 /usr/bin/google-chrome-stable \
    --remote-debugging-port=$CDP_PORT \
    --user-data-dir="$PROFILE_DIR" \
    --no-first-run \
    --no-default-browser-check \
    --window-size=1280,900 \
    "https://arena.ai" &

CHROME_PID=$!

# Wait for CDP
for i in {1..30}; do
    sleep 1
    if curl -s http://127.0.0.1:$CDP_PORT/json/version | grep -q webSocketDebuggerUrl; then
        echo "Chrome ready (CDP port $CDP_PORT)"
        break
    fi
done

echo ""
read -p "Press ENTER after you've logged in to Arena AI... "

# Save cookies using Python
python3 - <<'PYTHONSCRIPT'
import json
import time
from pathlib import Path

CDP_PORT = 9223
PROJECT_ROOT = Path("/home/aoutifra/Desktop/yt")
ARENA_AUTH_COOKIES = {
    "arena-auth-prod-v1",
    "arena-auth-prod-v1-code-verifier",
    "cf_clearance",
    "__cf_bm",
    "user_country_code",
}

# Get next account name
accounts_file = PROJECT_ROOT / "credentials" / "arena_accounts.json"
if accounts_file.exists():
    data = json.loads(accounts_file.read_text())
    existing = {a["name"] for a in data.get("accounts", [])}
else:
    data = {"accounts": [], "current_index": 0}
    existing = set()

idx = 1
while True:
    name = f"arena_verified_{idx:03d}"
    if name not in existing:
        account_name = name
        break
    idx += 1

print(f"   Saving as: {account_name}")

# Connect via Playwright
try:
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")

    pw_cookies = []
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
            })

    browser.close()
    pw.stop()

    if not pw_cookies:
        print("   ERROR: No cookies found")
        exit(1)

    print(f"   Found {len(pw_cookies)} cookies")

    # Check for auth cookie
    has_auth = any(c["name"] == "arena-auth-prod-v1" for c in pw_cookies)
    if not has_auth:
        print("   WARNING: No arena-auth-prod-v1 cookie - you may not be logged in")

    # Filter and save
    auth_cookies = [c for c in pw_cookies if c.get("name") in ARENA_AUTH_COOKIES]
    if auth_cookies:
        data["accounts"].append({
            "name": account_name,
            "cookies": auth_cookies,
            "added_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "last_used": "",
            "rate_limited_at": "",
        })
        data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        accounts_file.write_text(json.dumps(data, indent=2))
        print(f"   Saved '{account_name}' with {len(auth_cookies)} auth cookies")
    else:
        print("   ERROR: No Arena auth cookies found")
        exit(1)

    print("\n   Done!")

except Exception as e:
    print(f"   ERROR: {e}")
    exit(1)
PYTHONSCRIPT

# Kill Chrome
kill $CHROME_PID 2>/dev/null
