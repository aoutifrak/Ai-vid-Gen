#!/bin/bash
# entrypoint.sh — Launch Chrome with CDP remote debugging
#
# Env vars:
#   CDP_PORT     — debugging port (default 9222)
#   CHROME_FLAGS — extra Chrome flags
#   HEADLESS     — "true" for headless (default), "false" for headed

set -e

CDP_PORT="${CDP_PORT:-9222}"
HEADLESS="${HEADLESS:-true}"
PROFILE_DIR="/home/chrome/chrome-profile"

# ── Fix ownership on bind-mounted profile ─────────────────────────
# When the host profile is mounted in, it may be owned by a different uid.
# Remove stale lock files that prevent Chrome from starting.
rm -f "${PROFILE_DIR}/SingletonLock" "${PROFILE_DIR}/SingletonCookie" \
      "${PROFILE_DIR}/SingletonSocket" 2>/dev/null || true

# dbus errors are harmless in headless mode — no action needed

FLAGS=(
    "--remote-debugging-port=${CDP_PORT}"
    "--remote-debugging-address=0.0.0.0"
    "--user-data-dir=${PROFILE_DIR}"
    "--no-first-run"
    "--no-default-browser-check"
    "--disable-background-networking"
    "--disable-client-side-phishing-detection"
    "--disable-default-apps"a
    "--disable-hang-monitor"
    "--disable-popup-blocking"
    "--disable-prompt-on-repost"
    "--disable-sync"
    "--disable-gpu"
    "--no-sandbox"
    "--disable-dev-shm-usage"
    "--disable-setuid-sandbox"
    "--metrics-recording-only"
    "--safebrowsing-disable-auto-update"
    "--window-size=1920,1080"
)

if [ "$HEADLESS" = "true" ]; then
    FLAGS+=("--headless=new")
fi

# Add any extra flags from env
if [ -n "$CHROME_FLAGS" ]; then
    FLAGS+=($CHROME_FLAGS)
fi

echo "[chrome-docker] Starting Chrome on CDP port ${CDP_PORT} (headless=${HEADLESS})"
exec google-chrome-stable "${FLAGS[@]}" about:blank
