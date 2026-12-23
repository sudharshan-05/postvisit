"""Container health check for the worker: healthy if its heartbeat file is under 60 s old.

    python -m src.workflow.worker_health
"""
import os
import sys
import time
from pathlib import Path

MAX_AGE_SECONDS = 60


def main() -> int:
    path = Path(os.getenv("HEARTBEAT_FILE", "/tmp/postvisit_worker_heartbeat"))
    try:
        age = time.time() - float(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        print("no heartbeat yet")
        return 1
    print(f"heartbeat {age:.0f}s old")
    return 0 if age < MAX_AGE_SECONDS else 1


if __name__ == "__main__":
    sys.exit(main())
