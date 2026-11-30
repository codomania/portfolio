#!/bin/bash
# Double-click (or run ./start.command in Terminal) to launch the portfolio dashboard.
# First run sets up a private Python environment in .venv (about 30 seconds). Stop with Ctrl+C.
cd "$(dirname "$0")" || exit 1
PY=python3
if ! command -v "$PY" >/dev/null || ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "Python 3.9 or newer is needed."
  echo "Install it from https://www.python.org/downloads/ (or run: xcode-select --install), then start again."
  read -r -p "Press Return to close." _; exit 1
fi
if [ ! -x .venv/bin/python ] || [ requirements.txt -nt .venv/.installed ]; then
  echo "Setting up (first run or after an update, takes ~30s)…"
  "$PY" -m venv .venv && ./.venv/bin/pip install -q --upgrade pip && ./.venv/bin/pip install -q -r requirements.txt \
    && touch .venv/.installed || { echo "Setup failed – see the messages above."; read -r -p "Press Return to close." _; exit 1; }
fi
# caffeinate keeps the Mac awake while the dashboard runs (only matters if you use phone access)
if command -v caffeinate >/dev/null; then exec caffeinate -i ./.venv/bin/python app.py "$@"; fi
exec ./.venv/bin/python app.py "$@"
