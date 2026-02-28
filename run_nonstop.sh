#!/usr/bin/env bash
# ───────────────────────────────────────────────────────────────
# run_nonstop.sh — Run the Reddit Compilation Pipeline nonstop
#
# Usage:
#   ./run_nonstop.sh              # default 60s delay between runs
#   ./run_nonstop.sh --delay 120  # 2 min between runs
#   ./run_nonstop.sh --dry-run    # test mode (no downloads)
#
# Logs go to: pipeline.log  (also printed to stdout)
# Stop with:  Ctrl+C  or  kill the process
# ───────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="/home/kali/Desktop/env"

# ── Colours ──
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'  # No colour

echo -e "${GREEN}═══════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  Reddit Compilation Pipeline — NONSTOP MODE${NC}"
echo -e "${GREEN}═══════════════════════════════════════════════════════${NC}"
echo ""

# ── Activate virtual environment ──
if [[ -f "${VENV_DIR}/bin/activate" ]]; then
    echo -e "${YELLOW}Activating venv: ${VENV_DIR}${NC}"
    source "${VENV_DIR}/bin/activate"
else
    echo -e "${RED}ERROR: Virtual environment not found at ${VENV_DIR}${NC}"
    echo "Create it with:  python3 -m venv ${VENV_DIR}"
    exit 1
fi

# ── Ensure we're in the project directory ──
cd "${SCRIPT_DIR}"

echo -e "${YELLOW}Working directory: $(pwd)${NC}"
echo -e "${YELLOW}Python: $(which python)${NC}"
echo -e "${YELLOW}Starting nonstop pipeline ... (Ctrl+C to stop)${NC}"
echo ""

# ── Run the pipeline in loop mode ──
# Pass any extra arguments through (--delay, --dry-run, --max-clips, etc.)
exec python main.py --loop "$@"
