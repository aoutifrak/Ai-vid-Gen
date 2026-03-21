"""test_arena_flow.py — Test ChromeVideoGenerator methods against live Arena AI."""
import sys, time, os, subprocess, signal, re, logging, json
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")

CDP_PORT = 9222
PROFILE_DIR = os.path.expanduser("~/Desktop/yt/credentials/chrome_arena_profile/arena_default")

# Kill existing CDP
try:
    result = subprocess.run(["lsof", "-ti", f":{CDP_PORT}"], capture_output=True, text=True, timeout=5)
    for pid in result.stdout.strip().split("\n"):
        pid = pid.strip()
        if pid and pid.isdigit():
            os.kill(int(pid), signal.SIGTERM)
    if result.stdout.strip():
        time.sleep(2)
except Exception:
    pass

# Remove locks
for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
    lock = Path(PROFILE_DIR) / name
    if lock.exists() or lock.is_symlink():
        try:
            lock.unlink()
        except Exception:
            pass

chrome = "/usr/bin/google-chrome-stable" if os.path.isfile("/usr/bin/google-chrome-stable") else "/usr/bin/google-chrome"
if not os.environ.get("DISPLAY"):
    os.environ["DISPLAY"] = ":0.0"

cmd = [
    chrome, f"--remote-debugging-port={CDP_PORT}", f"--user-data-dir={PROFILE_DIR}",
    "--no-first-run", "--no-default-browser-check", "--disable-sync", "--disable-gpu",
    "--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled",
    "--disable-automation", "--disable-infobars", "--window-size=1920,1080", "--headless=new",
    "about:blank",
]

print("Launching Chrome...")
chrome_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

import urllib.request
for i in range(30):
    time.sleep(1)
    try:
        resp = urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2)
        if "webSocketDebuggerUrl" in resp.read().decode():
            print(f"Chrome CDP ready ({i+1}s)")
            break
    except Exception:
        pass
else:
    chrome_proc.kill()
    sys.exit("Chrome did not start")

# Test ChromeVideoGenerator
sys.path.insert(0, ".")
from pipeline.chrome_video_generator import ChromeVideoGenerator

gen = ChromeVideoGenerator(headless=True, docker_chrome=True, cdp_host="127.0.0.1", cdp_port=CDP_PORT)
gen.start_browser()
page = gen._page

# Try applying saved Arena cookies before testing.
try:
    accounts_path = Path("credentials/arena_accounts.json")
    if accounts_path.exists():
        data = json.loads(accounts_path.read_text())
        for acc in data.get("accounts", []):
            cookies = acc.get("cookies", [])
            if any(c.get("name") == "arena-auth-prod-v1" and c.get("value") for c in cookies):
                if gen.apply_account_cookies(cookies):
                    print(f"Applied saved cookies from account: {acc.get('name', 'unknown')}")
                break
except Exception as e:
    print(f"Cookie preload skipped: {e}")

print("Navigating to /video...")
page.goto("https://arena.ai/video", wait_until="domcontentloaded", timeout=60000)
time.sleep(5)

# Accept cookie banner if present
for sel in ['button:has-text("Accept Cookies")', 'button:has-text("Accept")', 'button:has-text("Close")']:
    try:
        btn = page.query_selector(sel)
        if btn and btn.is_visible():
            btn.click()
            time.sleep(0.5)
    except Exception:
        pass

# Wait for cloudflare
body = ""
try:
    body = (page.inner_text("body") or "")[:500].lower()
except Exception:
    pass
if not body.strip() or "challenge" in body or "cloudflare" in body:
    print("Waiting for cloudflare...")
    for _ in range(30):
        time.sleep(1)
        try:
            body = (page.inner_text("body") or "")[:500].lower()
            if body.strip() and "challenge" not in body and "cloudflare" not in body:
                print("Cloudflare resolved")
                break
        except Exception:
            continue
    time.sleep(3)

# Show current buttons
print("\n=== Current page buttons ===")
buttons = page.evaluate("""() => {
    return Array.from(document.querySelectorAll('button')).map(el => ({
        text: (el.textContent || '').trim().substring(0, 50),
        aria: el.getAttribute('aria-label') || '',
        visible: el.getBoundingClientRect().width > 0,
    })).filter(b => b.visible);
}""")
for b in buttons:
    print(f"  text={b['text']!r} aria={b['aria']!r}")

# Test _select_video_mode
print("\n=== Testing _select_video_mode ===")
try:
    gen._select_video_mode(page)
    print("OK: _select_video_mode completed")
except Exception as e:
    print(f"ERROR in _select_video_mode: {e}")

# Type and submit
print("\n=== Typing and submitting prompt ===")
inp = page.query_selector('textarea[placeholder*="Describe"], textarea, [contenteditable="true"]')
if not inp:
    login_btn = page.query_selector('button:has-text("Login"), a:has-text("Login")')
    if login_btn and login_btn.is_visible():
        print("SKIP: Arena login required before prompt input is available")
        gen.stop_browser()
        chrome_proc.terminate()
        sys.exit(0)
    print("ERROR: No prompt input found after load")
    gen.stop_browser()
    chrome_proc.terminate()
    sys.exit(1)

inp.evaluate("el => { el.focus(); }")
time.sleep(0.3)
page.keyboard.press("Control+a")
time.sleep(0.1)
page.keyboard.press("Backspace")
time.sleep(0.2)
page.keyboard.type("A beautiful sunset over mountains", delay=8)
time.sleep(0.5)

def _composer_state(label: str):
    state = page.evaluate("""() => {
        const ta = document.querySelector('textarea[placeholder*="Describe"], textarea');
        const valLen = ta ? (ta.value || '').length : -1;
        const buttons = Array.from(document.querySelectorAll('button,[role="button"]')).map(el => ({
            text: (el.textContent || '').trim().substring(0, 40),
            aria: el.getAttribute('aria-label') || '',
            disabled: !!el.disabled,
            visible: (() => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; })(),
        })).filter(b => b.visible).slice(0, 20);
        return {valLen, buttons};
    }""")
    print(f"{label}: textarea_len={state['valLen']} buttons={state['buttons']}")

_composer_state("Before submit")

submitted = False
submit = page.query_selector('button[aria-label="Submit"], button[type="submit"]')
if submit and submit.is_visible() and submit.is_enabled():
    submit.click()
    submitted = True
    print("Submitted via button click")
    time.sleep(1.5)
    _composer_state("After button submit")

if not submitted:
    page.keyboard.press("Enter")
    print("Submitted via Enter key")
    time.sleep(1.5)
    _composer_state("After Enter")

    # Fallback many UIs use Ctrl+Enter for send
    page.keyboard.press("Control+Enter")
    print("Submitted via Ctrl+Enter")
    time.sleep(1.5)
    _composer_state("After Ctrl+Enter")

    # Last-resort: click likely send button near the composer via JS
    clicked = page.evaluate("""() => {
        const ta = document.querySelector('textarea[placeholder*="Describe"], textarea');
        if (!ta) return false;
        let root = ta.parentElement;
        for (let i = 0; i < 5 && root; i++) root = root.parentElement;
        const scope = root || document;
        const cands = Array.from(scope.querySelectorAll('button,[role="button"]'));
        for (const el of cands) {
            const r = el.getBoundingClientRect();
            if (!(r.width > 0 && r.height > 0)) continue;
            if (el.disabled) continue;
            const a = (el.getAttribute('aria-label') || '').toLowerCase();
            const t = (el.textContent || '').trim().toLowerCase();
            if (a.includes('add files') || t.includes('add files')) continue;
            if (a.includes('video') || t === 'video') continue;
            el.click();
            return true;
        }
        return false;
    }""")
    print(f"Submitted via JS composer click: {clicked}")
    time.sleep(1.5)
    _composer_state("After JS composer click")

# Test _check_and_click_make_video immediately
print("\n=== Testing _check_and_click_make_video (2s after submit) ===")
result = gen._check_and_click_make_video(page)
print(f"Result: {result}")

# Show video/make related buttons
btns = page.evaluate("""() => {
    return Array.from(document.querySelectorAll('button')).map(el => ({
        text: (el.textContent || '').trim().substring(0, 50),
        aria: el.getAttribute('aria-label') || '',
        visible: el.getBoundingClientRect().width > 0,
    })).filter(b => {
        const a = (b.aria || '').toLowerCase();
        const t = (b.text || '').toLowerCase();
        return a.includes('video') || a.includes('make') || t.includes('video') || t.includes('make') ||
               a.includes('redo') || a.includes('download') || a.includes('generat');
    });
}""")
print(f"Relevant buttons after make_video click: {btns}")

# Wait for video
print("\n=== Waiting for video generation ===")
for t in range(1, 85):
    time.sleep(5)
    elapsed = 2 + t * 5

    make_btn = page.query_selector('button[aria-label="Make video"]')
    make_visible = make_btn.is_visible() if make_btn else False

    # Click make video again if it appears and is clickable.
    if make_visible:
        try:
            gen._check_and_click_make_video(page)
        except Exception:
            pass

    videos = page.evaluate("""() => {
        const urls = [];
        document.querySelectorAll('video').forEach(v => {
            const s = v.src || v.currentSrc || '';
            if (s && !s.includes('thumbnail')) urls.push(s.substring(0, 150));
        });
        return urls;
    }""")

    body_snippet = ""
    try:
        body_snippet = (page.inner_text("body") or "")[:300]
    except Exception:
        pass

    pct = re.search(r"(\d+)%", body_snippet)
    pct_str = f" ({pct.group(0)})" if pct else ""
    generating = "Generating" in body_snippet

    print(f"  {elapsed}s: make_btn={make_visible}, generating={generating}{pct_str}, videos={len(videos)}")

    if videos:
        for v in videos:
            print(f"    VIDEO: {v}")
        print(f"\n*** SUCCESS: Video found at {elapsed}s ***")
        break
else:
    print("\n*** TIMEOUT: No video found after 420s ***")

gen.stop_browser()
chrome_proc.terminate()
try:
    chrome_proc.wait(timeout=5)
except Exception:
    chrome_proc.kill()
print("\nDone.")
