#!/bin/bash
# chrome-docker.sh — Manage the Docker Chrome container for Grok pipeline
#
# Usage:
#   ./chrome-docker.sh start       Start Chrome in headless mode
#   ./chrome-docker.sh stop        Stop Chrome container
#   ./chrome-docker.sh restart     Restart Chrome container
#   ./chrome-docker.sh auth        Start Chrome in headed mode for login
#   ./chrome-docker.sh status      Check if Chrome is running
#   ./chrome-docker.sh logs        Tail container logs
#   ./chrome-docker.sh build       Build the Docker image

set -euo pipefail
cd "$(dirname "$0")"

COMPOSE="docker compose"
# Fallback for older docker-compose
if ! docker compose version &>/dev/null 2>&1; then
    COMPOSE="docker-compose"
fi

case "${1:-help}" in
    build)
        echo "🔨 Building Chrome Docker image..."
        $COMPOSE build chrome
        echo "✅ Build complete"
        ;;

    start)
        echo "🚀 Starting Chrome container (headless)..."
        $COMPOSE up -d chrome
        # Wait for CDP to be ready
        echo -n "   Waiting for CDP..."
        for i in $(seq 1 30); do
            if curl -sf http://127.0.0.1:9222/json/version >/dev/null 2>&1; then
                echo " ready! (${i}s)"
                echo "✅ Chrome running at CDP port 9222"
                exit 0
            fi
            echo -n "."
            sleep 1
        done
        echo " timeout!"
        echo "❌ Chrome did not start within 30s"
        $COMPOSE logs chrome
        exit 1
        ;;

    stop)
        echo "🛑 Stopping Chrome container..."
        $COMPOSE down
        echo "✅ Chrome stopped"
        ;;

    restart)
        $0 stop
        sleep 2
        $0 start
        ;;

    auth)
        echo "🔐 Starting Chrome for authentication (headed mode)..."
        echo "   A Chrome window will open. Log into grok.com, then close the window."
        echo ""
        # Run Chrome with display forwarding for headed mode
        xhost +local:docker 2>/dev/null || true
        $COMPOSE run --rm \
            -e HEADLESS=false \
            -e DISPLAY="${DISPLAY:-:0}" \
            -v /tmp/.X11-unix:/tmp/.X11-unix \
            chrome
        echo ""
        echo "✅ Auth complete. Cookies saved in credentials/chrome_cdp_profile/."
        echo "   Now run: ./chrome-docker.sh start"
        ;;

    status)
        if curl -sf http://127.0.0.1:9222/json/version >/dev/null 2>&1; then
            echo "✅ Chrome is running (CDP port 9222)"
            curl -s http://127.0.0.1:9222/json/version | python3 -m json.tool 2>/dev/null || true
        else
            echo "❌ Chrome is not running"
        fi
        ;;

    logs)
        $COMPOSE logs -f chrome
        ;;

    *)
        echo "Chrome Docker Manager for Grok Pipeline"
        echo ""
        echo "Usage: $0 <command>"
        echo ""
        echo "Commands:"
        echo "  build     Build the Docker image"
        echo "  start     Start Chrome in headless mode"
        echo "  stop      Stop Chrome container"
        echo "  restart   Restart Chrome container"
        echo "  auth      Start Chrome in headed mode to log into Grok"
        echo "  status    Check if Chrome is running"
        echo "  logs      Tail container logs"
        ;;
esac
