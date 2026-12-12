from pathlib import Path
import sys

LAUNCHER_DIRECTORY = Path(__file__).resolve().parent
if str(LAUNCHER_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(LAUNCHER_DIRECTORY))

from remote_exec_mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main(launcher_path=Path(__file__)))
