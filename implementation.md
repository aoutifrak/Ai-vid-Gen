# Arena AI Browser-Based Video Generation — Implementation Guide

## Overview

This document describes the browser-based video generation flow using **Botasaurus** to automate Arena AI (`https://arena.ai/video`). The flow handles login, prompt submission, terms agreement, video polling, and download.

**Entry point:** `pipeline.botasaurus_adapter.botasaurus_generate_video(email, password, prompt, output_dir)`

---

## Constants

| Name                 | Value | Description                              |
|----------------------|-------|------------------------------------------|
| `ARENA_URL`          | `https://arena.ai` | Base URL                      |
| `MAX_VIDEO_RETRIES`  | `2`   | Outer retry count for the entire flow    |
| `VIDEO_POLL_INTERVAL`| `15`  | Seconds between video readiness polls    |
| `VIDEO_TIMEOUT`      | `300` | Max seconds to wait for video generation |

---

## Step-by-Step Flow

### Step 1: Open Arena Video Page

- **Action:** `driver.google_get("https://arena.ai/video", bypass_cloudflare=True)`
- **Wait:** 3 seconds for page load
- **Why `google_get`:** Bypasses Cloudflare challenge automatically

### Step 2: Accept Cookies

- **Action:** Click cookie consent banner via JS injection (`_accept_cookies(driver)`)
- **Selectors tried (in order):**
  - `button[id*="accept"]`
  - `button[id*="cookie"]`
  - `button[id*="consent"]`
  - `a[id*="accept"]`
  - `[class*="cookie"] button`
  - `[class*="consent"] button`
  - `[data-testid*="accept"]`
  - `[data-testid*="cookie"]`

### Step 3: Click Login Button (top bar)

- **Detection:** Scan all `<button>` and `<a>` elements for text matching `Login`, `Sign in`, or `Log in`
- **If no login button found:** User is already logged in → skip to Step 8

### Step 4: Enter Email

- **Wait for field (10 iterations × 1s):**
  - `input[type="email"]` ← **primary selector**
  - `input[name="email"]`
  - `input[autocomplete="email"]`
  - `input[placeholder*="mail"]`
  - `input[placeholder*="Mail"]`
- **Placeholder:** `"Your email"`
- **Input method:** `_js_type(driver, 'input[type="email"]', email)` — uses real keystrokes via `driver.clear()` + `driver.type()` to trigger React state validation
- **Why real keystrokes:** The "Continue with email" button stays disabled unless React detects input events

### Step 5: Click "Continue with email"

- **Selector:** First `<button>` whose `textContent.toLowerCase()` contains both `"continue"` and `"email"`
- **Wait:** 3 seconds after click

### Step 6: Handle Agree Button + Password Field

**Poll loop (20 iterations × 1s):**

1. **Check for Agree button first:**
   - **XPath:** `//button[normalize-space()='Agree']`
   - **Abs XPath:** `/html[1]/body[1]/div[5]/div[2]/button[1]`
   - **CSS class hint:** Contains `bg-interactive-cta`
   - **JS detection:** Scan all `<button>` for text `Agree`, `I Agree`, or `AGREE` (visible + not disabled)
   - **Action:** Click it, wait 3s, continue polling

2. **Check for password field:**
   - `input[type="password"]` ← **primary selector**
   - `input[name="password"]`
   - `input[autocomplete="current-password"]`
   - **Placeholder:** `"Password"`

- **Fallback if neither found after 20 polls:** Press Enter key to try dismissing any blocking dialog

### Step 7: Enter Password

- **Selector:** `input[type="password"]` (detected in Step 6)
- **Input method:** `_js_set_input(driver, 'input[type="password"]', password)` — uses JavaScript native `HTMLInputElement.prototype.value` setter
- **Why JS setter (not keystrokes):** `driver.type()` clicks the target element first, which shifts focus away from where we want in multi-input dialogs. The JS setter avoids click-based focus issues.

### Step 8: Click Login Submit Button

- **Primary selector:** `button[type="submit"]` with `textContent.trim()` equals `Login`
  - **XPath:** `//button[@type='submit'][normalize-space()='Login']`
  - **Abs XPath:** `/html[1]/body[1]/div[5]/div[1]/div[1]/form[1]/button[2]`
  - **Note:** It's the **second** button inside the form — the first is a different control
- **Fallback 1:** Any `<button>` with text `Login`, `Sign in`, or `Log in` (visible)
- **Fallback 2:** `form button[type="submit"]` (first one inside a `<form>`)
- **Fallback 3:** Press Enter in the password field + submit parent `<form>`

**Important:** There are multiple `button[type="submit"]` on the page. Sidebar submit buttons have **empty text**. Always match by text content first.

### Step 9: Wait for Login Dialog to Close

- **Poll (10 iterations × 2s):**
  1. Check and click any Agree button that appeared after login
  2. Check if login dialog is still visible:
     - `input[type="password"]` still visible → dialog still open
     - Page text contains `"Login to your account"` AND `"Forgot your password"` → still open
- **After dialog closes:** `document.activeElement.blur()` to prevent focus leak to prompt field

### Step 10: Navigate to /video

- **Check:** If current URL doesn't contain `/video`, navigate: `driver.get("https://arena.ai/video")`
- **Wait:** 3 seconds + accept cookies again

### Step 11: Enter Prompt

- **Primary selector:** `textarea[name="message"]` ← **main selector**
  - **Placeholder:** `"Describe your video…"`
- **Alternative selectors:**
  - `textarea[placeholder*="escri"]`
  - `textarea[placeholder*="prompt"]`
  - `textarea[placeholder*="video"]`
  - `textarea[name="prompt"]`
- **Fallback:** First visible `<textarea>` where `name !== "g-recaptcha-response"`
- **Input method:** `_js_set_input(driver, 'textarea[name="message"]', prompt)` — uses `HTMLTextAreaElement.prototype.value` setter
- **Note:** Hidden `textarea[name="g-recaptcha-response"]` exists on page — must be excluded

### Step 12: Click Prompt Submit

- **Strategy 1 (primary):** Find `button[type="submit"]` in the same container as `textarea[name="message"]`:
  - Walk up to 5 parent levels from the textarea
  - Find `button[type="submit"]` that is visible (`offsetParent !== null`) and not disabled
  - **Result tag:** `container-submit`
- **Strategy 2:** Last visible `button[type="submit"]` on page with `getBoundingClientRect().bottom > 200` (skip header buttons)
- **Strategy 3:** Any button with text containing `generate`, `submit`, `send`, `create`, or `go`
- **Strategy 4:** Press Enter on the textarea

### Step 13: Click Agree (Post-Submission)

- **Timing:** 3 seconds after prompt submit, then poll 10 iterations × 1s
- **Selector:** Same as Step 6 — button with text `Agree` or `I Agree`
- **XPath:** `//button[normalize-space()='Agree']`
- **Abs XPath:** `/html[1]/body[1]/div[5]/div[2]/button[1]`
- **This is critical:** Arena shows a terms agreement dialog after the **first** prompt submission for an account. Video generation does not start until Agree is clicked.

### Step 14: Poll for Video

- **Polling interval:** 15 seconds
- **Timeout:** 300 seconds (5 minutes)
- **Each poll checks:**

  1. **Agree button** — click if it reappears during generation
  2. **Error/rate-limit detection:**
     - Page text containing `rate limit`, `too many requests`, `try again later` → return rate-limited
     - Elements with `[class*="error"]`, `[role="alert"]`, `.toast-error` → return error
  3. **Video URL detection (primary):**
     - `<video>` elements with `src` attribute (HTTP URLs)
     - `<video> <source>` elements
     - `<a>` elements with `href` containing `.mp4` or `download` attribute
     - Compare against pre-submission video URLs to find **new** ones
  4. **Blob video detection (fallback):**
     - `<video>` with `blob:` src and `readyState >= 2` → video playing
     - Wait 5 more seconds, then re-check for HTTP URL (Arena often switches from blob to final URL)
  5. **HTML regex (last resort):**
     - Scan full page HTML for pattern: `https?://[^"'\s]+\.mp4[^"'\s]*`
     - Return the last match

- **Verified video URL format:** `https://d8jfryg4dyqir6b8.public.blob.vercel-storage.com/*.mp4`

### Step 15: Download Video

- **Method:** `requests.get(video_url, timeout=120, headers={"Referer": "https://arena.ai"})`
- **Validation:** HTTP 200 + file size > 50 KB
- **Output filename:** `arena_video_{unix_timestamp}.mp4`
- **Output directory:** `output_dir` parameter or `data/temp_clips/`

---

## Input Method Summary

| Field           | Selector                       | Method          | Reason                                         |
|-----------------|--------------------------------|-----------------|-------------------------------------------------|
| Email           | `input[type="email"]`          | `_js_type`      | Real keystrokes needed for React validation     |
| Password        | `input[type="password"]`       | `_js_set_input` | JS setter avoids focus-jump from `driver.type()` click |
| Prompt textarea | `textarea[name="message"]`     | `_js_set_input` | JS setter (HTMLTextAreaElement prototype)        |

### `_js_type(driver, selector, text)`
```python
driver.clear(selector)
driver.type(selector, text)
```
- Uses real keyboard events — triggers React onChange/onInput
- Clicks the element first (can cause focus issues in multi-input forms)

### `_js_set_input(driver, selector, text)`
```python
driver.run_js("""
    const el = document.querySelector(args.sel);
    const proto = el.tagName === 'TEXTAREA'
        ? HTMLTextAreaElement.prototype
        : HTMLInputElement.prototype;
    const nativeSetter = Object.getOwnPropertyDescriptor(proto, 'value').set;
    nativeSetter.call(el, args.val);
    el.dispatchEvent(new Event('input', {bubbles: true}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
""", {"sel": selector, "val": text})
```
- No click/focus — safe for multi-input dialogs
- Uses correct prototype based on element tag (HTMLInputElement vs HTMLTextAreaElement)
- Dispatches synthetic `input` + `change` events

---

## Return Value

### Success
```json
{
    "status": "success",
    "video_url": "https://d8jfryg4dyqir6b8.public.blob.vercel-storage.com/video.mp4",
    "video_path": "/path/to/data/temp_clips/arena_video_1774600152.mp4",
    "prompt": "A cinematic drone shot..."
}
```

### Failure
```json
{
    "status": "failed",
    "prompt": "...",
    "reason": "Rate limited"
}
```

### Rate Limited (special case)
```json
{
    "status": "failed",
    "prompt": "...",
    "reason": "Rate limited",
    "rate_limited": true
}
```

---

## Integration with Main Pipeline

The browser-based generator is exposed as `BotasaurusVideoGenerator` in `pipeline/botasaurus_video_generator.py`. It implements the same interface as `ArenaVideoGenerator`:

- `start_browser()` / `stop_browser()` — no-ops (botasaurus manages its own browser)
- `is_browser_alive()` → always `True`
- `restart_browser()` — no-op
- `login_with_credentials(email, password)` — stores credentials for subsequent generate calls
- `generate_clip(prompt_text, output_path, ...)` → `GenerationResult`

Select it in `main.py` via `--generator botasaurus` or `"video_generator": "botasaurus"` in `config.json`.
