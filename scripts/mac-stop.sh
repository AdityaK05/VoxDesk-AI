#!/usr/bin/env bash
# Stop the background dashboard started by mac-start.sh. Asterisk and Ollama are
# left alone; stop them with 'ast core stop gracefully' / their own controls.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f var/dashboard.pid ]; then
  kill "$(cat var/dashboard.pid)" 2>/dev/null || true
  rm -f var/dashboard.pid
  echo "Dashboard stopped."
else
  echo "No dashboard PID file found."
fi
