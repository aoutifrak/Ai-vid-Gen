#!/bin/bash
# setup_uploads.sh — Set up YouTube/TikTok upload capability

set -e

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_ROOT"

# Activate virtual environment
if [ ! -d "/home/kali/Desktop/env" ]; then
    echo "❌ Virtual environment not found at /home/kali/Desktop/env"
    exit 1
fi
source /home/kali/Desktop/env/bin/activate

echo "🔧 SortsMaker Upload Setup"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

# Check for Camoufox (required for YouTube/TikTok uploaders)
if ! python3 -c "import camoufox" 2>/dev/null; then
    echo ""
    echo "⚠️  Camoufox not found. Install it:"
    echo "   pip install camoufox[geoip]"
    echo "   camoufox fetch"
    echo ""
fi

# Check for g4f (required for AI headline generation)
if ! python3 -c "import g4f" 2>/dev/null; then
    echo ""
    echo "⚠️  g4f not found. Install it:"
    echo "   pip install g4f"
    echo ""
fi

echo ""
echo "📋 Configuration:"
echo ""
echo "  Enable uploads by editing .env:"
echo "    YOUTUBE_ENABLED=true"
echo "    YOUTUBE_CHANNEL=default"
echo "    YOUTUBE_PRIVACY=PUBLIC"
echo "    TIKTOK_ENABLED=true"
echo "    TIKTOK_ACCOUNT=default"
echo ""
echo "🔐 Authenticate YouTube:"
echo "   python3 -m pipeline.youtube_uploader auth [channel_name]"
echo ""
echo "🎵 Authenticate TikTok:"
echo "   python3 -m pipeline.tiktok_uploader auth [account_name]"
echo ""
echo "✅ Then run the pipeline normally:"
echo "   python3 main.py"
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
