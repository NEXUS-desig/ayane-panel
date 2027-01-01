#!/bin/sh
# Ayane Panel launcher for Linux / macOS / other POSIX systems.
#
# Usage:
#   ./start.sh                              # listens on config host:port (default 0.0.0.0:8098)
#   ./start.sh --port 8098 --host 127.0.0.1
#   ./start.sh --config /etc/ayane-panel/config.json
#   ./start.sh --set-password [USER]        # change the login password, then exit
#
# Requires Python 3.9+ (standard library only). No pip install step.
set -eu

DIR=$(CDPATH= cd "$(dirname "$0")" && pwd)

if command -v python3 >/dev/null 2>&1; then
    PYTHON=python3
elif command -v python >/dev/null 2>&1; then
    PYTHON=python
else
    echo "Ayane Panel: Python 3.9+ not found (need python3 or python on PATH)." >&2
    exit 127
fi

exec "$PYTHON" "$DIR/panel.py" "$@"
