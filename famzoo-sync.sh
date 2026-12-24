#!/bin/bash
# Keep the wrapper's arguments and working directory for existing CLI callers.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
PYTHON="$SCRIPT_DIR/venv/bin/python3"

if [ ! -x "$PYTHON" ]; then
    echo "Error: Virtual environment not found. Run python3 -m venv venv and install requirements.txt." >&2
    exit 1
fi

if [ -d "$SCRIPT_DIR/venv/browsers" ]; then
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$SCRIPT_DIR/venv/browsers}"
fi

exec "$PYTHON" "$SCRIPT_DIR/sync_job.py" "$@"
