#!/usr/bin/env python3
"""
test_grok_api.py — Monitor network requests to discover Grok's actual API endpoints.

This script uses Playwright to intercept and log all network requests made during
video generation on grok.com/imagine to discover the actual API endpoints.
"""

import os
import sys
import time
import json
import logging
import subprocess
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

CDP_PORT = 9222
PROFILE_DIR = os.path.expanduser("~/Desktop/yt/credentials/chrome_grok_profile/grok_default")
GROK_URL = "https://grok.com"

# Track all requests
api_requests = []


def main():
    """Launch Chrome, monitor network requests, and log all API calls."""

    # Find Chrome binary
    chrome_paths = [
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    chrome_binary = None
    for p in chrome_paths:
        if os.path.isfile(p):
            chrome_binary = p
            break

    if not chrome_binary:
        print("ERROR: Chrome binary not found")
        sys.exit(1)

    print(f"Using Chrome: {chrome_binary}")

    # Launch Chrome with CDP
    chrome_cmd = [
        chrome_binary,
        f"--remote-debugging-port={CDP_PORT}",
        "--no-first-run",
        "--no-default-browser-check",
        f"--user-data-dir={PROFILE_DIR}",
        "--disable-blink-features=AutomationControlled",
    ]

    print(f"Launching Chrome on CDP port {CDP_PORT}...")
    chrome_proc = subprocess.Popen(chrome_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(3)

    # Connect with Playwright
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("ERROR: playwright not installed. Run: pip install playwright")
        chrome_proc.terminate()
        sys.exit(1)

    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = ctx.pages[0] if ctx.pages else ctx.new_page()

    # ── Network request/response interceptor ──
    def on_request(request):
        """Log all outgoing requests."""
        url = request.url
        method = request.method
        headers = request.headers

        # Only log grok.com requests
        if "grok.com" in url or "x.ai" in url:
            req_data = {
                "type": "request",
                "method": method,
                "url": url,
                "headers": dict(headers),
                "timestamp": time.time(),
            }

            # Try to get POST data
            try:
                post_data = request.post_data
                if post_data:
                    req_data["post_data"] = post_data[:1000]  # First 1000 chars
            except:
                pass

            api_requests.append(req_data)
            logger.info(f"→ {method} {url[:120]}")

    def on_response(response):
        """Log all responses."""
        url = response.url
        status = response.status
        headers = response.headers

        # Only log grok.com responses
        if "grok.com" in url or "x.ai" in url:
            resp_data = {
                "type": "response",
                "status": status,
                "url": url,
                "headers": dict(headers),
                "timestamp": time.time(),
            }

            # Try to get response body for API calls
            if "/api/" in url or "x.ai" in url:
                try:
                    body = response.text()
                    resp_data["body"] = body[:2000]  # First 2000 chars
                except:
                    pass

            api_requests.append(resp_data)
            logger.info(f"← {status} {url[:120]}")

    # Attach listeners
    page.on("request", on_request)
    page.on("response", on_response)

    # Navigate to /imagine
    print(f"\nNavigating to {GROK_URL}/imagine...")
    page.goto(f"{GROK_URL}/imagine", wait_until="domcontentloaded", timeout=60000)
    time.sleep(5)

    # Wait for page to be ready
    print("\nWaiting for page to load...")
    time.sleep(3)

    # Type a test prompt
    inp = page.query_selector('[contenteditable="true"]')
    if inp:
        print("\nTyping test prompt...")
        inp.evaluate("el => { el.focus(); }")
        time.sleep(0.5)
        page.keyboard.type("A cat walking on the moon", delay=20)
        time.sleep(1)

        # Submit
        print("\nSubmitting prompt...")
        submit = page.query_selector('button[aria-label="Submit"]')
        if submit and submit.is_visible() and submit.is_enabled():
            submit.click()
        else:
            page.keyboard.press("Enter")

        # Wait and monitor requests for 60 seconds
        print("\nMonitoring network requests for 60 seconds...")
        for i in range(12):
            time.sleep(5)
            print(f"  ... {(i+1)*5}s elapsed, {len(api_requests)} requests captured")

        print("\n" + "=" * 80)
        print("NETWORK REQUEST ANALYSIS")
        print("=" * 80)

        # Group requests by URL pattern
        request_patterns = {}
        for req in api_requests:
            url = req.get("url", "")
            # Extract path without query params
            path = url.split("?")[0].split(GROK_URL)[-1]
            if path not in request_patterns:
                request_patterns[path] = []
            request_patterns[path].append(req)

        # Print summary
        print(f"\nTotal requests captured: {len(api_requests)}")
        print(f"Unique endpoints: {len(request_patterns)}")
        print("\nEndpoint Summary:")
        for path, reqs in sorted(request_patterns.items()):
            methods = set(r.get("method", "?") for r in reqs if r.get("type") == "request")
            print(f"  {', '.join(methods):8s} {path}")

        # Save full details to JSON
        output_file = Path("grok_api_requests.json")
        with open(output_file, "w") as f:
            json.dump(api_requests, f, indent=2)
        print(f"\nFull request log saved to: {output_file}")

        # Look for video generation API
        print("\n" + "=" * 80)
        print("VIDEO GENERATION API DETECTION")
        print("=" * 80)

        video_api_candidates = []
        for req in api_requests:
            url = req.get("url", "")
            method = req.get("method", "")

            # Look for POST requests that might be video generation
            if method == "POST" and any(keyword in url.lower() for keyword in ["generate", "video", "imagine", "create", "submit"]):
                video_api_candidates.append(req)

        if video_api_candidates:
            print(f"\nFound {len(video_api_candidates)} potential video generation API calls:")
            for req in video_api_candidates:
                print(f"\n  Method: {req.get('method')}")
                print(f"  URL: {req.get('url')}")
                print(f"  Headers: {json.dumps(req.get('headers', {}), indent=4)}")
                if req.get('post_data'):
                    print(f"  POST Data: {req.get('post_data')[:500]}")
        else:
            print("\nNo obvious video generation API calls detected.")
            print("This might mean Grok uses WebSockets or a different approach.")

    else:
        print("ERROR: Could not find prompt input!")

    # Cleanup
    pw.stop()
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
