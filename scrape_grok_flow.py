"""
scrape_grok_flow.py — Scrape the Grok /imagine page to understand the actual UI flow.

Connects to the existing Chrome CDP session, navigates to /imagine,
submits a test prompt, and logs every button/element that appears during generation.
"""

import os
import sys
import time
import json
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Use the same profile/port as ChromeVideoGenerator
CDP_PORT = 9222
PROFILE_DIR = os.path.expanduser("~/Desktop/yt/credentials/chrome_grok_profile/grok_default")
GROK_URL = "https://grok.com"


def dismiss_popups(page):
    """Dismiss any popups or modals on the Grok page."""
    dismissed_count = 0
    try:
        # Check for modal dialogs
        modal_selectors = [
            'div[role="dialog"]',
            'div[role="alertdialog"]',
            'div.modal',
            'div[data-state="open"]',
            '[aria-modal="true"]',
        ]

        for modal_sel in modal_selectors:
            try:
                modals = page.query_selector_all(modal_sel)
                for modal in modals:
                    if modal.is_visible():
                        print(f"  Found visible modal: {modal_sel}")
                        # Try clicking dismiss buttons inside the modal
                        dismiss_texts = [
                            'Close', 'OK', 'Got it', 'Dismiss',
                            'Maybe later', 'No thanks', 'Not now'
                        ]
                        for btn_text in dismiss_texts:
                            try:
                                btn = modal.query_selector(f'button:has-text("{btn_text}")')
                                if btn and btn.is_visible():
                                    btn.click()
                                    print(f"  ✓ Dismissed modal via '{btn_text}' button")
                                    dismissed_count += 1
                                    time.sleep(0.5)
                                    break
                            except Exception:
                                pass
            except Exception:
                pass

        # Generic dismiss buttons
        dismiss_selectors = [
            'button[aria-label="Close"]',
            'button[aria-label="Dismiss"]',
            'button:has-text("Close")',
            'button:has-text("Dismiss")',
            'button:has-text("OK")',
            'button:has-text("Got it")',
        ]

        for sel in dismiss_selectors:
            try:
                btns = page.query_selector_all(sel)
                for btn in btns:
                    if btn.is_visible():
                        btn.click()
                        print(f"  ✓ Dismissed popup via: {sel}")
                        dismissed_count += 1
                        time.sleep(0.3)
            except Exception:
                pass

        # Press Escape as fallback
        try:
            page.keyboard.press("Escape")
            print(f"  ✓ Pressed Escape key")
            time.sleep(0.3)
        except Exception:
            pass

        if dismissed_count > 0:
            print(f"  Total popups dismissed: {dismissed_count}")
        else:
            print(f"  No popups found to dismiss")

    except Exception as e:
        print(f"  Popup dismissal error: {e}")

    return dismissed_count


def dump_page_elements(page, label=""):
    """Dump all interactive elements on the page."""
    print(f"\n{'='*80}")
    print(f"  PAGE DUMP: {label}")
    print(f"  URL: {page.url}")
    print(f"{'='*80}")

    # Raw body text first (for debugging empty pages / challenges)
    try:
        body_text = (page.inner_text("body") or "")[:1500]
        print(f"\n  BODY TEXT (first 1500 chars):\n    {body_text[:1500]}")
    except Exception as e:
        print(f"\n  BODY TEXT: <error: {e}>")

    # Raw HTML snippet
    try:
        html = page.evaluate("() => document.body ? document.body.innerHTML.substring(0, 3000) : '<no body>'")
        print(f"\n  RAW HTML (first 3000 chars):\n    {html}")
    except Exception as e:
        print(f"\n  RAW HTML: <error: {e}>")

    # Check for modal/popup elements
    modals = page.evaluate("""() => {
        const results = [];
        const selectors = [
            'div[role="dialog"]', 'div[role="alertdialog"]',
            '[aria-modal="true"]', 'div.modal', 'div[data-state="open"]'
        ];
        selectors.forEach(sel => {
            document.querySelectorAll(sel).forEach(el => {
                const rect = el.getBoundingClientRect();
                if (rect.width > 0 && rect.height > 0) {
                    results.push({
                        selector: sel,
                        visible: true,
                        width: rect.width,
                        height: rect.height,
                        innerText: (el.textContent || '').substring(0, 200).trim()
                    });
                }
            });
        });
        return results;
    }""")
    if modals:
        print(f"\n  MODAL/POPUP ELEMENTS ({len(modals)} total):")
        for m in modals:
            print(f"    [VISIBLE] selector={m['selector']!r} size={m['width']:.0f}x{m['height']:.0f}")
            print(f"              text={m['innerText']!r}")

    # All buttons
    buttons = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('button, [role="button"], a[role="button"]').forEach(el => {
            const rect = el.getBoundingClientRect();
            results.push({
                tag: el.tagName,
                text: (el.textContent || '').trim().substring(0, 100),
                ariaLabel: el.getAttribute('aria-label') || '',
                className: (el.className || '').toString().substring(0, 100),
                visible: rect.width > 0 && rect.height > 0,
                disabled: el.disabled || false,
                id: el.id || '',
                dataTestId: el.getAttribute('data-testid') || '',
                type: el.type || '',
            });
        });
        return results;
    }""")
    print(f"\n  BUTTONS ({len(buttons)} total):")
    for b in buttons:
        vis = "✓" if b['visible'] else "✗"
        dis = " [DISABLED]" if b['disabled'] else ""
        print(f"    [{vis}]{dis} <{b['tag']}> text={b['text']!r} aria={b['ariaLabel']!r} id={b['id']!r} data-testid={b['dataTestId']!r}")

    # All inputs
    inputs = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('input, textarea, [contenteditable="true"]').forEach(el => {
            const rect = el.getBoundingClientRect();
            results.push({
                tag: el.tagName,
                type: el.type || '',
                placeholder: el.placeholder || '',
                ariaLabel: el.getAttribute('aria-label') || '',
                contentEditable: el.contentEditable,
                visible: rect.width > 0 && rect.height > 0,
                className: (el.className || '').toString().substring(0, 100),
            });
        });
        return results;
    }""")
    print(f"\n  INPUTS ({len(inputs)} total):")
    for inp in inputs:
        vis = "✓" if inp['visible'] else "✗"
        print(f"    [{vis}] <{inp['tag']}> type={inp['type']!r} placeholder={inp['placeholder']!r} aria={inp['ariaLabel']!r} editable={inp['contentEditable']}")

    # All links with interesting text
    links = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('a').forEach(el => {
            const text = (el.textContent || '').trim();
            if (text.length > 0 && text.length < 50) {
                const rect = el.getBoundingClientRect();
                results.push({
                    text: text,
                    href: (el.href || '').substring(0, 100),
                    visible: rect.width > 0 && rect.height > 0,
                });
            }
        });
        return results;
    }""")
    print(f"\n  LINKS ({len(links)} total):")
    for l in links:
        vis = "✓" if l['visible'] else "✗"
        print(f"    [{vis}] {l['text']!r} -> {l['href']!r}")

    # Dropdown / menu items
    menus = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('[role="menu"], [role="listbox"], [role="menuitem"], [role="option"], [role="menuitemradio"], [data-radix-collection-item]').forEach(el => {
            const rect = el.getBoundingClientRect();
            results.push({
                tag: el.tagName,
                role: el.getAttribute('role') || '',
                text: (el.textContent || '').trim().substring(0, 100),
                visible: rect.width > 0 && rect.height > 0,
                ariaChecked: el.getAttribute('aria-checked') || '',
            });
        });
        return results;
    }""")
    if menus:
        print(f"\n  MENU/DROPDOWN ITEMS ({len(menus)} total):")
        for m in menus:
            vis = "✓" if m['visible'] else "✗"
            chk = f" [checked={m['ariaChecked']}]" if m['ariaChecked'] else ""
            print(f"    [{vis}]{chk} <{m['tag']}> role={m['role']!r} text={m['text']!r}")

    # Video elements
    videos = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('video').forEach(v => {
            results.push({
                src: v.src || v.currentSrc || '',
                poster: v.poster || '',
                width: v.videoWidth,
                height: v.videoHeight,
            });
        });
        return results;
    }""")
    if videos:
        print(f"\n  VIDEO ELEMENTS ({len(videos)} total):")
        for v in videos:
            print(f"    src={v['src'][:100]!r} poster={v['poster'][:60]!r} {v['width']}x{v['height']}")

    # Images
    images = page.evaluate("""() => {
        const results = [];
        document.querySelectorAll('img').forEach(el => {
            const rect = el.getBoundingClientRect();
            if (rect.width > 50 && rect.height > 50) {
                results.push({
                    src: (el.src || '').substring(0, 120),
                    alt: (el.alt || '').substring(0, 60),
                    width: rect.width,
                    height: rect.height,
                });
            }
        });
        return results;
    }""")
    if images:
        print(f"\n  LARGE IMAGES ({len(images)} total):")
        for img in images:
            print(f"    {img['width']:.0f}x{img['height']:.0f} alt={img['alt']!r} src={img['src']!r}")

    # Any element with text containing "video" or "make" or "generate"
    relevant = page.evaluate("""() => {
        const results = [];
        const all = document.querySelectorAll('*');
        for (const el of all) {
            if (el.children.length > 0) continue; // only leaf nodes
            const txt = (el.textContent || '').trim().toLowerCase();
            if (txt && (txt.includes('video') || txt.includes('make') || txt.includes('generate') || txt.includes('aurora') || txt.includes('image'))) {
                if (txt.length < 80) {
                    const rect = el.getBoundingClientRect();
                    results.push({
                        tag: el.tagName,
                        text: (el.textContent || '').trim(),
                        visible: rect.width > 0 && rect.height > 0,
                        className: (el.className || '').toString().substring(0, 80),
                    });
                }
            }
        }
        return results;
    }""")
    if relevant:
        print(f"\n  ELEMENTS WITH 'video/make/generate/aurora/image' TEXT ({len(relevant)} total):")
        for r in relevant:
            vis = "✓" if r['visible'] else "✗"
            print(f"    [{vis}] <{r['tag']}> text={r['text']!r} class={r['className']!r}")

    print(f"\n{'='*80}\n")


def main():
    from playwright.sync_api import sync_playwright
    import subprocess, signal

    # Launch Chrome with CDP
    chrome_bin = None
    for p in ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable", "/usr/bin/chromium", "/usr/bin/chromium-browser"]:
        if os.path.isfile(p):
            chrome_bin = p
            break
    if not chrome_bin:
        print("Chrome not found!")
        sys.exit(1)

    # Kill any existing CDP on port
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

    # Remove lock files
    from pathlib import Path
    profile = Path(PROFILE_DIR)
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        lock = profile / name
        if lock.exists() or lock.is_symlink():
            try:
                lock.unlink()
            except Exception:
                pass

    if not os.environ.get("DISPLAY"):
        os.environ["DISPLAY"] = ":0.0"

    cmd = [
        chrome_bin,
        f"--remote-debugging-port={CDP_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--disable-gpu",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-blink-features=AutomationControlled",
        "--disable-automation",
        "--disable-infobars",
        "--window-size=1920,1080",
        "--headless=new",
        "about:blank",
    ]
    print(f"Launching Chrome on CDP port {CDP_PORT}...")
    chrome_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # Wait for CDP
    import urllib.request
    for i in range(30):
        time.sleep(1)
        try:
            resp = urllib.request.urlopen(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2)
            if "webSocketDebuggerUrl" in resp.read().decode():
                print(f"Chrome CDP ready (took {i+1}s)")
                break
        except Exception:
            pass
    else:
        print("Chrome did not start!")
        chrome_proc.kill()
        sys.exit(1)

    pw = sync_playwright().start()

    # Connect to existing Chrome CDP
    cdp_url = f"http://127.0.0.1:{CDP_PORT}"
    print(f"Connecting to Chrome CDP at {cdp_url}...")
    browser = pw.chromium.connect_over_cdp(cdp_url)

    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()

    # Navigate to /imagine
    imagine_url = f"{GROK_URL}/imagine"
    print(f"Navigating to {imagine_url}...")
    page.goto(imagine_url, wait_until="domcontentloaded", timeout=60_000)
    time.sleep(5)

    # Check for Cloudflare / empty page
    body_text = ""
    try:
        body_text = (page.inner_text("body") or "")[:500].lower()
    except Exception:
        pass
    if "challenge" in body_text or "cloudflare" in body_text or not body_text.strip():
        print("Cloudflare or empty page detected, waiting up to 30s...")
        for _ in range(30):
            time.sleep(1)
            try:
                body_text = (page.inner_text("body") or "")[:500].lower()
                if body_text.strip() and "challenge" not in body_text and "cloudflare" not in body_text:
                    print("Page loaded after Cloudflare wait")
                    break
            except Exception:
                continue
        time.sleep(3)

    print("\n" + "=" * 80)
    print("  STEP 1: PAGE LOADED — BEFORE ANY ACTION")
    print("=" * 80)
    dump_page_elements(page, "After page load")

    # Dismiss any popups after page load
    print("\n" + "=" * 80)
    print("  STEP 2: DISMISSING POPUPS")
    print("=" * 80)
    dismiss_popups(page)
    time.sleep(1)
    dump_page_elements(page, "After dismissing popups")

    # Try clicking model selector to see dropdown
    btn = page.query_selector('button[aria-label="Model select"]')
    if btn and btn.is_visible():
        print("\n>>> Clicking model select button...")
        btn.click()
        time.sleep(2)
        dump_page_elements(page, "After clicking model select")
        page.keyboard.press("Escape")
        time.sleep(1)

    # Dismiss popups again before typing (in case new ones appeared)
    print("\n>>> Dismissing popups before typing prompt...")
    dismiss_popups(page)
    time.sleep(0.5)

    # Type a simple test prompt (DO NOT submit yet)
    inp = page.query_selector('[contenteditable="true"]')
    if inp:
        print("\n>>> Typing test prompt...")
        inp.evaluate("el => { el.focus(); }")
        time.sleep(0.3)
        page.keyboard.type("A cat walking on the moon", delay=10)
        time.sleep(1)
        dump_page_elements(page, "After typing prompt (before submit)")

        # Submit
        print("\n>>> Submitting prompt...")
        submit = page.query_selector('button[aria-label="Submit"]')
        if submit and submit.is_visible() and submit.is_enabled():
            submit.click()
        else:
            page.keyboard.press("Enter")
        time.sleep(2)
        dump_page_elements(page, "2s after submit")

        # Poll every 5 seconds for 120 seconds to capture the full flow
        for t in range(1, 25):
            time.sleep(5)
            elapsed = 2 + t * 5
            print(f"\n>>> Polling at {elapsed}s after submit...")
            dump_page_elements(page, f"{elapsed}s after submit")

            # Check if video appeared
            videos = page.query_selector_all("video")
            if videos:
                print(f"  *** VIDEO ELEMENT FOUND at {elapsed}s! ***")
                for v in videos:
                    src = v.evaluate("el => el.src || el.currentSrc || ''")
                    print(f"      src={src[:120]}")
                break
    else:
        print("ERROR: Could not find prompt input!")

    pw.stop()
    # Kill Chrome
    try:
        chrome_proc.terminate()
        chrome_proc.wait(timeout=5)
    except Exception:
        try:
            chrome_proc.kill()
        except Exception:
            pass
    print("\nDone.")


if __name__ == "__main__":
    main()
