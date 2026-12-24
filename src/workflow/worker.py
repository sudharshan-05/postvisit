"""
PostVisit AI - background processing for uploaded consultations.

Uploads become rows in the durable job queue (src/workflow/job_queue.py). Who runs them:

  WORKER_MODE=inline (default)  this API process runs a JobRunner (WORKER_THREADS threads, default 2).
  WORKER_MODE=external          the API only queues; a separate worker process runs them
                                (python -m src.workflow.worker_main; docker-compose service "worker").

A job whose process stops is not lost: its lease expires and a worker claims it again
(attempt + 1, up to 3). See docs/reliability.md.
"""

import os
import sys
import logging
from typing import Any, Dict, List, Optional
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.workflow.orchestrator import WorkflowOrchestrator, get_workflow_orchestrator
from src.workflow.job_queue import InMemoryJobStore
from src.workflow.job_runner import JobRunner, STOP_DEADLINE_SECONDS

logger = logging.getLogger("postvisit.worker")


def worker_mode() -> str:
    mode = os.getenv("WORKER_MODE", "inline").strip().lower()
    return mode if mode in ("inline", "external") else "inline"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


class BackgroundWorker:
    """Queues consultation jobs and, in inline mode, runs them in this process."""

    def __init__(
        self,
        orchestrator: Optional[WorkflowOrchestrator] = None,
        max_workers: Optional[int] = None,
        store=None,
        mode: Optional[str] = None,
    ):
        self.orchestrator = orchestrator or get_workflow_orchestrator()
        self.max_workers = max_workers or _env_int("WORKER_THREADS", 2)
        # A worker built without a store (tests) gets its own, so it never runs jobs queued
        # by another worker's orchestrator. get_background_worker() passes the shared one.
        self.store = store if store is not None else InMemoryJobStore()
        self.mode = mode or worker_mode()
        self.runner: Optional[JobRunner] = None

    # ---------------------------------------------------------------- queueing
    def enqueue(
        self,
        consultation_id: str,
        workflow_run_id: str,
        media_path: str,
        original_filename: str,
        media_type: str = "application/octet-stream",
        language: str = "ta",
        live_transcript_path: Optional[str] = None
    ) -> Dict[str, Any]:
        """Adds the job to the durable queue and returns at once."""
        payload = {"media_path": media_path, "original_filename": original_filename,
                   "media_type": media_type, "language": language}
        if live_transcript_path:
            payload["live_transcript_path"] = live_transcript_path
        job = self.store.enqueue(consultation_id, workflow_run_id, payload)
        logger.info(f"Queued job {job['id']} [consultation_id={consultation_id}, mode={self.mode}]")
        if self.mode == "inline":
            self._ensure_runner().wake()
        return job

    def _ensure_runner(self) -> JobRunner:
        if self.runner is None:
            self.runner = JobRunner(self.store, lambda: self.orchestrator, threads=self.max_workers, mode="inline")
            self.runner.start()
        return self.runner

    def has_active_job(self, consultation_id: str) -> bool:
        job = self.store.for_consultation(consultation_id)
        return bool(job) and job["status"] in ("queued", "running")

    # ---------------------------------------------------------------- kept for direct callers and tests
    def _job_wrapper(self, consultation_id: str, workflow_run_id: str, media_path: str,
                     original_filename: str, media_type: str, language: str) -> None:
        """Runs one workflow now, outside the queue; a crash ends as FAILED, not stuck."""
        try:
            self.orchestrator.execute_workflow(
                consultation_id=consultation_id, workflow_run_id=workflow_run_id, media_path=media_path,
                original_filename=original_filename, media_type=media_type, language=language)
        except Exception as e:
            logger.error(f"Unhandled exception for consultation [{consultation_id}]: {e}", exc_info=True)
            self._mark_failed(consultation_id, workflow_run_id, e)

    def _mark_failed(self, consultation_id: str, workflow_run_id: str, exc: Exception) -> None:
        message = f"Processing stopped by an internal error ({type(exc).__name__}). Please re-upload."
        try:
            self.orchestrator.consultation_repo.update_failed(
                consultation_id=consultation_id, error_code="WORKER_CRASH", error_message=message)
        except Exception as update_err:
            logger.error(f"Could not mark consultation [{consultation_id}] failed: {update_err}")
        try:
            self.orchestrator.workflow_repo.update_workflow_run_status(
                workflow_run_id=workflow_run_id, status="FAILED",
                error_code="WORKER_CRASH", error_message=f"{type(exc).__name__}: {str(exc)[:500]}")
        except Exception as update_err:
            logger.error(f"Could not mark workflow run [{workflow_run_id}] failed: {update_err}")

    # ---------------------------------------------------------------- lifecycle
    def startup(self) -> None:
        """Marks runs interrupted without a queued job as failed, then starts the inline runner."""
        recovered = self.orchestrator.recover_pending_workflows(has_active_job=self.has_active_job)
        logger.info(f"Startup recovery: {recovered} interrupted workflow(s) marked for re-upload; "
                    f"queued jobs are resumed by the {self.mode} worker.")
        if self.mode == "inline":
            self._ensure_runner()
            # Jobs run in this process: keep the speech models loaded here, and transcribe
            # live recordings here (docs/latency.md).
            from src.live_transcription import start_live_transcriber
            from src.workflow.model_warmup import preload_models_in_background
            preload_models_in_background()
            start_live_transcriber()

    def shutdown(self, deadline_seconds: Optional[float] = None) -> List[str]:
        """Stops claiming jobs and gives the jobs in hand up to the deadline to finish."""
        if self.runner is None:
            return []
        deadline = deadline_seconds if deadline_seconds is not None else float(
            _env_int("WORKER_STOP_DEADLINE_SECONDS", int(STOP_DEADLINE_SECONDS)))
        runner, self.runner = self.runner, None  # a later startup() starts a new runner
        from src.live_transcription import stop_live_transcriber
        stop_live_transcriber()
        return runner.stop(deadline)

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "store": getattr(self.store, "kind", "?"),
                "threads": self.max_workers if self.mode == "inline" else None,
                "busy": self.runner.busy if self.runner else 0,
                "models": _model_status() if self.mode == "inline" else None}


def _model_status() -> Dict[str, Any]:
    from src.workflow.model_warmup import model_status
    return model_status()


_worker_instance: Optional[BackgroundWorker] = None


def get_background_worker() -> BackgroundWorker:
    """The process's worker, on the shared job store (Supabase when migrated, else memory)."""
    global _worker_instance
    if _worker_instance is None:
        from src.workflow.job_queue import get_job_store
        _worker_instance = BackgroundWorker(store=get_job_store())
    return _worker_instance
