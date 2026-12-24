#!/bin/bash
# Keep the wrapper's arguments and working directory for existing CLI callers.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" || exit 1
PYTHON="$SCRIPT_DIR/venv/bin/python3"

if [ ! -x "$PYTHON" ]; then
    if command -v python3 >/dev/null 2>&1; then
        exec python3 "$SCRIPT_DIR/sync_job.py" --missing-venv "$@"
    fi
    echo "Error: Virtual environment not found. Run python3 -m venv venv and install requirements.txt." >&2
    exit 1
fi

exec "$PYTHON" "$SCRIPT_DIR/sync_job.py" "$@"
