#!/usr/bin/env sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON_BIN=$(command -v python3 || command -v python)
exec "$PYTHON_BIN" -I -B "$SCRIPT_DIR/server.py" --mode http --host 127.0.0.1 --auto-port --tunnel "$@"
