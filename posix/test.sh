#!/usr/bin/env sh
set -eu
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
PYTHON_BIN=$(command -v python3 || command -v python)
exec "$PYTHON_BIN" -I -B -m unittest discover -s "$SCRIPT_DIR" -p "test_*.py" -v
