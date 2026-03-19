"""test_grok_flow.py — Test ChromeVideoGenerator methods against live Grok."""
import sys, time, os, subprocess, signal, re, logging
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")

CDP_PORT = 9222
PROFILE_DIR = os.path.expanduser("~/Desktop/yt/credentials/chrome_grok_profile/grok_default")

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

print("Navigating to /imagine...")
page.goto("https://grok.com/imagine", wait_until="domcontentloaded", timeout=60000)
time.sleep(5)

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

# Check for popups/modals
print("\n=== Checking for popups/modals ===")
modals = page.evaluate("""() => {
    const selectors = [
        'div[role="dialog"]', 'div[role="alertdialog"]',
        '[aria-modal="true"]', 'div.modal'
    ];
    let found = [];
    selectors.forEach(sel => {
        document.querySelectorAll(sel).forEach(el => {
            const rect = el.getBoundingClientRect();
            if (rect.width > 0 && rect.height > 0) {
                found.push({
                    selector: sel,
                    text: (el.textContent || '').substring(0, 100)
                });
            }
        });
    });
    return found;
}""")
if modals:
    print(f"  Found {len(modals)} visible modal(s):")
    for m in modals:
        print(f"    {m['selector']}: {m['text']!r}")
    print("  Dismissing popups...")
    gen._dismiss_popups(page)
    time.sleep(1)
else:
    print("  No modals found")

# Test _select_video_mode
print("\n=== Testing _select_video_mode ===")
try:
    gen._select_video_mode(page)
    print("OK: _select_video_mode completed")
except Exception as e:
    print(f"ERROR in _select_video_mode: {e}")

# Type and submit
print("\n=== Typing and submitting prompt ===")
inp = page.query_selector('[contenteditable="true"]')
if not inp:
    print("ERROR: No prompt input found!")
    gen.stop_browser()
    chrome_proc.terminate()
    sys.exit(1)

inp.evaluate("el => { el.focus(); }")
time.sleep(0.3)
page.keyboard.type("A beautiful sunset over mountains", delay=8)
time.sleep(0.5)
submit = page.query_selector('button[aria-label="Submit"]')
if submit and submit.is_visible() and submit.is_enabled():
    submit.click()
    print("Submitted via button click")
else:
    page.keyboard.press("Enter")
    print("Submitted via Enter key")
time.sleep(2)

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
for t in range(1, 40):
    time.sleep(5)
    elapsed = 2 + t * 5

    make_btn = page.query_selector('button[aria-label="Make video"]')
    make_visible = make_btn.is_visible() if make_btn else False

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
    print("\n*** TIMEOUT: No video found after 200s ***")

gen.stop_browser()
chrome_proc.terminate()
try:
    chrome_proc.wait(timeout=5)
except Exception:
    chrome_proc.kill()
print("\nDone.")
