"""A sign of life for Docker and Kubernetes, because the agent service has no port that they could ask.

`python -m agents.alive` ends with exit code 0 if the agent service in the same container is alive.
"""

import sys
import tempfile
import time
from pathlib import Path

FILE = Path(tempfile.gettempdir()) / "opspilot-agents-alive"
SILENT = 30  # seconds without a sign that are still fine


def show() -> None:
    """Called every few seconds from the event loop. If that hangs, the signs stop."""
    FILE.touch()


def main() -> None:
    try:
        silent = time.time() - FILE.stat().st_mtime
    except FileNotFoundError:
        sys.exit("The agent service has not started yet.")
    if silent > SILENT:
        sys.exit(f"The agent service has not shown a sign of life for {silent:.0f} seconds.")


if __name__ == "__main__":
    main()
