"""
PostVisit AI - worker loop over the durable job queue (docs/reliability.md, section 3).

One JobRunner per process. It claims one job per thread, renews the job's lease
while the workflow runs, writes a heartbeat for /health, and on stop() finishes the
job in hand up to a deadline. Used two ways:

  inline   - inside the API process (WORKER_MODE=inline, the default): same behaviour
             as before for a single process, now through the job queue.
  external - in its own process or container (python -m src.workflow.worker_main), the
             API only queues jobs (WORKER_MODE=external). A long transcription then
             cannot slow the API, and a worker crash does not take the API down.

Stage timeouts: the orchestrator reports each stage; a stage running past its
timeout stops lease renewal. In a separate worker process the process then exits
(Docker restarts it) and the job is claimed again with attempt + 1: a thread stuck
in native speech-recognition code cannot be stopped any other way. Inside the API
process the timeout is logged only, because exiting would take the API down.
"""

import logging
import os
import shutil
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.workflow.job_queue import LEASE_SECONDS

logger = logging.getLogger("postvisit.workflow.runner")

HEARTBEAT_SECONDS = 10.0
POLL_SECONDS = 1.0
STOP_DEADLINE_SECONDS = 120.0

# Seconds per stage. TRANSCRIBING also gets 3 s per second of audio (CPU speech
# recognition runs at roughly real time; 3x leaves room on a busy host).
STAGE_TIMEOUTS = {
    "VALIDATING_INPUT": 60, "PROCESSING_AUDIO": 180, "TRANSCRIBING": 300,
    "VALIDATING_TRANSCRIPT": 60, "EXTRACTING_MEDICAL_DATA": 420, "VALIDATING_MEDICAL_DATA": 60,
    "PERSISTING_RESULT": 120,
}
TRANSCRIBE_SECONDS_PER_AUDIO_SECOND = 3.0


def stage_timeout(stage: str, audio_seconds: Optional[float]) -> float:
    base = float(STAGE_TIMEOUTS.get(stage, 300))
    if stage == "TRANSCRIBING" and audio_seconds:
        base += TRANSCRIBE_SECONDS_PER_AUDIO_SECOND * float(audio_seconds)
    return base


def upload_dir() -> Path:
    """Where uploads wait for the worker: a volume shared by the API and worker containers."""
    configured = os.getenv("UPLOAD_DIR", "").strip()
    path = Path(configured) if configured else Path(os.getenv("TMPDIR") or os.getenv("TEMP") or "/tmp")
    path.mkdir(parents=True, exist_ok=True)
    return path


class _Running:
    def __init__(self, job: Dict[str, Any]):
        self.job = job
        self.stage = "QUEUED"
        self.stage_started = time.monotonic()
        self.audio_seconds: Optional[float] = None
        self.timed_out = False
        self.lease_lost = False
        self.last_renewed = time.monotonic()  # the claim itself set the lease


class JobRunner:
    def __init__(self, store, orchestrator_factory: Callable[[], Any], threads: int = 1,
                 worker_id: Optional[str] = None, lease_seconds: int = LEASE_SECONDS,
                 exit_on_stage_timeout: bool = False, mode: str = "inline",
                 poll_seconds: float = POLL_SECONDS, heartbeat_seconds: float = HEARTBEAT_SECONDS):
        self.store = store
        self.orchestrator_factory = orchestrator_factory
        self.threads = max(1, threads)
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
        self.lease_seconds = lease_seconds
        self.tick_seconds = min(lease_seconds / 3.0, 2.0)  # stage-timeout checks
        self.exit_on_stage_timeout = exit_on_stage_timeout
        self.mode = mode
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self._stopping = threading.Event()
        self._running: Dict[str, _Running] = {}
        self._lock = threading.Lock()
        self._loops: List[threading.Thread] = []
        self._wake = threading.Event()

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._beat()
        for i in range(self.threads):
            t = threading.Thread(target=self._loop, name=f"pv-job-{i}", daemon=True)
            t.start()
            self._loops.append(t)
        threading.Thread(target=self._maintain, name="pv-job-lease", daemon=True).start()
        logger.info(f"Job runner {self.worker_id} started ({self.mode}, {self.threads} thread(s)).")

    def wake(self) -> None:
        """A job was just queued in this process: claim it without waiting for the next poll."""
        self._wake.set()

    def stop(self, deadline_seconds: float = STOP_DEADLINE_SECONDS) -> List[str]:
        """Stop claiming; wait up to the deadline for jobs in hand. Returns ids of jobs left running
        (their lease expires and another worker claims them)."""
        self._stopping.set()
        self._wake.set()
        t0 = time.monotonic()
        for t in self._loops:
            t.join(timeout=max(0.0, deadline_seconds - (time.monotonic() - t0)))
        with self._lock:
            left = [r.job["id"] for r in self._running.values()]
        if left:
            logger.warning(f"Job runner stopping with {len(left)} job(s) unfinished; their leases will expire "
                           f"and they will be retried: {left}")
        else:
            logger.info("Job runner stopped cleanly.")
        return left

    @property
    def busy(self) -> int:
        with self._lock:
            return len(self._running)

    # ---------------------------------------------------------------- loops
    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                job = self.store.claim(self.worker_id, self.lease_seconds)
            except Exception as exc:
                logger.warning(f"Could not claim a job: {str(exc)[:200]}")
                job = None
            if job is None:
                self._wake.wait(self.poll_seconds)
                self._wake.clear()
                continue
            self._run(job)

    def _maintain(self) -> None:
        """Lease renewal, stage timeouts, heartbeat, failing jobs that ran out of attempts."""
        last_beat = 0.0
        while not (self._stopping.is_set() and not self.busy):
            now = time.monotonic()
            with self._lock:
                running = list(self._running.values())
            for r in running:
                limit = stage_timeout(r.stage, r.audio_seconds)
                if not r.timed_out and now - r.stage_started > limit:
                    r.timed_out = True
                    logger.error(f"Job {r.job['id']} stage {r.stage} ran past its {limit:.0f}s timeout.")
                    self._on_stage_timeout(r)
                # Renew once a third of the lease has passed (every 20 s for a 60 s lease); the
                # loop itself ticks every 2 s for the stage timeouts. Renewing on every tick
                # was 30 database calls a minute per running job.
                if not r.timed_out and not r.lease_lost and now - r.last_renewed >= self.lease_seconds / 3.0:
                    try:
                        if not self.store.renew(r.job, self.worker_id, self.lease_seconds):
                            r.lease_lost = True
                            logger.error(f"Job {r.job['id']}: lease lost (another worker may have it).")
                        else:
                            r.last_renewed = now
                    except Exception as exc:
                        logger.warning(f"Lease renewal failed for {r.job['id']}: {str(exc)[:200]}")
            if now - last_beat >= self.heartbeat_seconds:
                self._beat()
                last_beat = now
                try:
                    for job in self.store.reap_exhausted():
                        self._mark_consultation_failed(job, "WORKER_LOST",
                                                       "Processing stopped repeatedly (worker lost). Please re-upload.")
                except Exception as exc:
                    logger.warning(f"Could not check for exhausted jobs: {str(exc)[:200]}")
            time.sleep(self.tick_seconds)

    def _beat(self) -> None:
        # A file the container health check reads (deploy/docker-compose.yml), so Docker can
        # restart a worker whose loop stopped, even while the database is unreachable.
        beat_file = os.getenv("HEARTBEAT_FILE", "").strip()
        if beat_file:
            try:
                Path(beat_file).write_text(str(time.time()), encoding="utf-8")
            except OSError as exc:
                logger.warning(f"Could not write heartbeat file: {exc}")
        try:
            with self._lock:
                current = next(iter(self._running), None)
            self.store.heartbeat(self.worker_id, current_job=current,
                                 info={"mode": self.mode, "pid": os.getpid(), "threads": self.threads,
                                       "busy": self.busy, "stopping": self._stopping.is_set()})
        except Exception as exc:
            logger.warning(f"Heartbeat failed: {str(exc)[:200]}")

    def _on_stage_timeout(self, r: _Running) -> None:
        msg = f"Stage {r.stage} timed out on attempt {r.job['attempt']}."
        if self.exit_on_stage_timeout:
            try:
                self.store.finish(r.job, self.worker_id, error=msg, retry=True)
            finally:
                logger.critical(f"{msg} Exiting so the container restarts and the job is retried.")
                logging.shutdown()
                os._exit(3)
        logger.error(f"{msg} (inline worker: logged only)")

    # ---------------------------------------------------------------- one job
    def _run(self, job: Dict[str, Any]) -> None:
        state = _Running(job)
        with self._lock:
            self._running[job["id"]] = state
        payload = job.get("payload") or {}
        cid = job["consultation_id"]
        error, retry = None, False
        try:
            if job["attempt"] > 1:
                logger.warning(f"Resuming consultation {cid}: attempt {job['attempt']} of {job['max_attempts']}.")
            orchestrator = self.orchestrator_factory()
            media = self._media_path(orchestrator, job)
            if media is None:
                error = "The uploaded file is no longer available on this worker."
                self._mark_consultation_failed(job, "MEDIA_MISSING", error + " Please re-upload.")
                logger.error(f"Job {job['id']}: {error}")
            else:
                def on_stage(stage: str, audio_seconds: Optional[float] = None) -> None:
                    state.stage, state.stage_started = stage, time.monotonic()
                    if audio_seconds:
                        state.audio_seconds = audio_seconds

                extra = {}
                live = payload.get("live_transcript_path")
                if live and Path(live).exists():
                    extra["live_transcript_path"] = live  # words heard during the recording
                result = orchestrator.execute_workflow(
                    consultation_id=cid, workflow_run_id=job["workflow_run_id"], media_path=str(media),
                    original_filename=payload.get("original_filename") or Path(str(media)).name,
                    media_type=payload.get("media_type") or "application/octet-stream",
                    language=payload.get("language") or "ta", on_stage=on_stage, **extra)
                if isinstance(result, dict) and result.get("status") == "failed":
                    # The workflow refused the input (bad or too long audio) and already marked the
                    # consultation failed: the same input would fail again, so no retry (section 6).
                    error = f"Workflow failed: {str(result.get('error') or '')[:500]}"
        except Exception as exc:
            logger.error(f"Job {job['id']} for consultation {cid} raised: {exc}", exc_info=True)
            error, retry = f"{type(exc).__name__}: {str(exc)[:500]}", True
        finally:
            with self._lock:
                self._running.pop(job["id"], None)
        try:
            recorded = self.store.finish(job, self.worker_id, error=error, retry=retry)
        except Exception as exc:
            logger.error(f"Could not record the end of job {job['id']}: {exc}")
            return
        if not recorded:
            logger.error(f"Job {job['id']}: result not recorded, the lease was lost to another worker.")
            return
        final = error is None or not retry or job["attempt"] >= job["max_attempts"]
        if error and retry and final:
            self._mark_consultation_failed(job, "WORKER_CRASH",
                                           f"Processing stopped by an internal error after {job['attempt']} "
                                           "attempt(s). Please re-upload.")
        if final:
            self._cleanup_upload(payload.get("media_path"))

    def _media_path(self, orchestrator, job) -> Optional[Path]:
        payload = job.get("payload") or {}
        local = payload.get("media_path")
        if local and Path(local).exists():
            return Path(local)
        # Another host or a lost volume: fetch the copy kept in storage.
        repo = orchestrator.consultation_repo
        storage_path = (repo.get_by_id(job["consultation_id"]) or {}).get("media_storage_path")
        if storage_path and getattr(repo, "is_connected", False):
            try:
                data = repo.client.storage.from_(repo.settings.SUPABASE_STORAGE_BUCKET).download(storage_path)
                target = upload_dir() / f"postvisit_job_{job['id']}" / Path(storage_path).name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                logger.info(f"Job {job['id']}: media fetched from storage ({storage_path}).")
                return target
            except Exception as exc:
                logger.warning(f"Job {job['id']}: could not fetch media from storage: {str(exc)[:200]}")
        return None

    @staticmethod
    def _cleanup_upload(media_path: Optional[str]) -> None:
        """Delete the upload once its job is finished for good (it is also kept in storage)."""
        if not media_path:
            return
        folder = Path(media_path).parent
        if folder.name.startswith(("postvisit_upload_", "postvisit_job_")):
            shutil.rmtree(folder, ignore_errors=True)

    def _mark_consultation_failed(self, job: Dict[str, Any], code: str, message: str) -> None:
        try:
            orchestrator = self.orchestrator_factory()
            orchestrator.consultation_repo.update_failed(consultation_id=job["consultation_id"], error_code=code,
                                                         error_message=message)
            orchestrator.workflow_repo.update_workflow_run_status(
                workflow_run_id=job["workflow_run_id"], status="FAILED", error_code=code, error_message=message)
        except Exception as exc:
            logger.error(f"Could not mark consultation {job['consultation_id']} failed: {exc}")
