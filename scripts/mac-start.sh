#!/usr/bin/env bash
# Start the VoxDesk dashboard (background) and gateway (foreground) on the Mac.
# Prerequisites: Parts 2-4 runbooks completed; Asterisk and Ollama already running.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -f .env ]; then set -a; . ./.env; set +a; fi
PYTHON="${VOXDESK_PYTHON:-.venv/bin/python}"
[ -x "$PYTHON" ] || { echo "Activate/prepare the voice venv first (see docs/voice.md)." >&2; exit 1; }

export VOXDESK_STATUS_FILE="${VOXDESK_STATUS_FILE:-var/status.json}"
mkdir -p var
"$PYTHON" -B -m voxdesk init >/dev/null

"$PYTHON" -B -m voxdesk.dashboard --port "${VOXDESK_DASHBOARD_PORT:-8800}" &
echo $! > var/dashboard.pid
echo "Dashboard PID $(cat var/dashboard.pid); token in var/dashboard.token"
trap 'scripts/mac-stop.sh' INT TERM

"$PYTHON" -B -m voxdesk.gateway "$@"
scripts/mac-stop.sh
