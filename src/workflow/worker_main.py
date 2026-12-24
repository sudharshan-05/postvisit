"""
PostVisit AI - standalone worker process (docs/reliability.md, section 3).

    python -m src.workflow.worker_main

Runs the job loop outside the API (WORKER_MODE=external on the API). Needs the shared
job table (Supabase, migration 008). Exits with code 2 if it is missing, so a
misconfigured container fails loudly instead of idling.

Stops gracefully on SIGTERM (docker stop), SIGINT (Ctrl+C) and, on Windows,
Ctrl+Break: no new jobs are claimed, and the job in hand gets up to
WORKER_STOP_DEADLINE_SECONDS (default 120) to finish. A job still running after the
deadline keeps its lease, which expires, and the job is claimed again.

Environment: WORKER_THREADS (default 1), WORKER_STOP_DEADLINE_SECONDS, UPLOAD_DIR.
"""

import logging
import os
import signal
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s [%(name)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("postvisit.worker_main")


def main() -> int:
    os.environ.setdefault("WORKER_MODE", "external")
    from src.workflow.job_queue import JobStoreError, get_job_store
    from src.workflow.job_runner import STOP_DEADLINE_SECONDS, JobRunner
    from src.workflow.orchestrator import get_workflow_orchestrator

    try:
        store = get_job_store()
    except JobStoreError as exc:
        logger.critical(str(exc))
        return 2
    if store.kind != "supabase":
        logger.critical("The standalone worker needs the shared job table; refusing to run on a private "
                        "in-memory queue that the API cannot see.")
        return 2

    threads = int(os.getenv("WORKER_THREADS", "1") or 1)
    deadline = float(os.getenv("WORKER_STOP_DEADLINE_SECONDS", STOP_DEADLINE_SECONDS) or STOP_DEADLINE_SECONDS)
    runner = JobRunner(store, get_workflow_orchestrator, threads=threads, exit_on_stage_timeout=True,
                       mode="external")
    stop = threading.Event()

    def on_signal(signum, _frame):
        logger.info(f"Signal {signum}: finishing the job in hand (up to {deadline:.0f}s), claiming no new jobs.")
        stop.set()

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)

    runner.start()
    # This process runs the jobs: load the speech models now, not on the first consultation,
    # and transcribe live recordings here (docs/latency.md).
    from src.live_transcription import start_live_transcriber, stop_live_transcriber
    from src.workflow.model_warmup import preload_models_in_background
    preload_models_in_background()
    start_live_transcriber()
    while not stop.wait(1.0):
        pass
    stop_live_transcriber()
    left = runner.stop(deadline)
    logger.info("Worker exiting" + (f" with {len(left)} job(s) to be retried." if left else "."))
    return 0


if __name__ == "__main__":
    sys.exit(main())
