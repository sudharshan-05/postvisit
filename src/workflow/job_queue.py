"""
PostVisit AI - durable job queue with leases (docs/reliability.md, section 3).

Each uploaded consultation becomes a job row. A worker claims one job at a time
with a lease (LEASE_SECONDS) and renews it while it works. If the worker dies, the
lease runs out and another worker (or the same one after a restart) claims the job
again, with attempt + 1, up to max_attempts. Completing or failing a job is fenced
by (lease_owner, attempt): a worker that lost its lease cannot overwrite the result
of the worker that took the job over.

Two stores with the same interface:
  InMemoryJobStore  - one process (tests, and the API's inline worker without a database).
  SupabaseJobStore  - shared by the API and worker containers (migration 008). No silent
                      fallback to memory: an API that queued jobs in its own memory while
                      the worker reads the database would lose every job.
"""

import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("postvisit.workflow.jobs")

LEASE_SECONDS = 60
DEFAULT_MAX_ATTEMPTS = 3
# A running job whose lease expired more than this long ago counts as lost (section 5 check).
LOST_AFTER_SECONDS = 600
HEARTBEAT_FRESH_SECONDS = 60


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def _parse(value: Any) -> Optional[datetime]:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


class JobStoreError(RuntimeError):
    """The shared job store is missing or unreachable."""


class InMemoryJobStore:
    """Thread-safe job store for one process."""

    kind = "memory"

    def __init__(self):
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self._heartbeats: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def check(self) -> None:
        return None

    def enqueue(self, consultation_id: str, workflow_run_id: str, payload: Dict[str, Any],
                max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> Dict[str, Any]:
        job = {"id": str(uuid.uuid4()), "consultation_id": consultation_id, "workflow_run_id": workflow_run_id,
               "payload": dict(payload), "status": "queued", "attempt": 0, "max_attempts": max_attempts,
               "lease_owner": None, "lease_expires_at": None, "last_error": None,
               "created_at": _iso(_now()), "updated_at": _iso(_now()), "started_at": None, "finished_at": None}
        with self._lock:
            self._jobs[job["id"]] = job
        return dict(job)

    def claim(self, worker_id: str, lease_seconds: int = LEASE_SECONDS) -> Optional[Dict[str, Any]]:
        now = _now()
        with self._lock:
            candidates = [j for j in self._jobs.values()
                          if j["status"] == "queued"
                          or (j["status"] == "running" and _parse(j["lease_expires_at"]) < now
                              and j["attempt"] < j["max_attempts"])]
            if not candidates:
                return None
            job = min(candidates, key=lambda j: j["created_at"])
            job.update(status="running", attempt=job["attempt"] + 1, lease_owner=worker_id,
                       lease_expires_at=_iso(now + timedelta(seconds=lease_seconds)),
                       started_at=job["started_at"] or _iso(now), updated_at=_iso(now))
            return dict(job)

    def _owned(self, job: Dict[str, Any], worker_id: str) -> Optional[Dict[str, Any]]:
        row = self._jobs.get(job["id"])
        if row and row["status"] == "running" and row["lease_owner"] == worker_id and row["attempt"] == job["attempt"]:
            return row
        return None

    def renew(self, job: Dict[str, Any], worker_id: str, lease_seconds: int = LEASE_SECONDS) -> bool:
        with self._lock:
            row = self._owned(job, worker_id)
            if not row:
                return False
            row.update(lease_expires_at=_iso(_now() + timedelta(seconds=lease_seconds)), updated_at=_iso(_now()))
            return True

    def finish(self, job: Dict[str, Any], worker_id: str, error: Optional[str] = None,
               retry: bool = False) -> bool:
        """Completed (no error), back in the queue (retry), or failed. False if the lease was lost."""
        with self._lock:
            row = self._owned(job, worker_id)
            if not row:
                return False
            if error and retry and row["attempt"] < row["max_attempts"]:
                row.update(status="queued", lease_owner=None, lease_expires_at=None, last_error=error[:1000])
            else:
                row.update(status="failed" if error else "completed", lease_owner=None, lease_expires_at=None,
                           last_error=(error or None) and error[:1000], finished_at=_iso(_now()))
            row["updated_at"] = _iso(_now())
            return True

    def release(self, job: Dict[str, Any], worker_id: str) -> bool:
        """Give a job back without using up an attempt (graceful stop before it started work)."""
        with self._lock:
            row = self._owned(job, worker_id)
            if not row:
                return False
            row.update(status="queued", attempt=row["attempt"] - 1, lease_owner=None, lease_expires_at=None,
                       updated_at=_iso(_now()))
            return True

    def reap_exhausted(self) -> List[Dict[str, Any]]:
        """Running jobs whose lease expired after their last attempt: marked failed and returned."""
        now, out = _now(), []
        with self._lock:
            for j in self._jobs.values():
                if (j["status"] == "running" and _parse(j["lease_expires_at"]) < now
                        and j["attempt"] >= j["max_attempts"]):
                    j.update(status="failed", lease_owner=None, finished_at=_iso(now), updated_at=_iso(now),
                             last_error=(j["last_error"] or "") + " Lease expired after the last attempt.")
                    out.append(dict(j))
        return out

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._jobs.get(job_id)
            return dict(row) if row else None

    def for_consultation(self, consultation_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            rows = [j for j in self._jobs.values() if j["consultation_id"] == consultation_id]
            return dict(max(rows, key=lambda j: j["created_at"])) if rows else None

    def heartbeat(self, worker_id: str, current_job: Optional[str] = None, info: Optional[dict] = None) -> None:
        with self._lock:
            hb = self._heartbeats.setdefault(worker_id, {"worker_id": worker_id, "started_at": _iso(_now())})
            hb.update(last_seen=_iso(_now()), current_job=current_job, info=info or {})

    def heartbeats(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(h) for h in self._heartbeats.values()]

    def stats(self) -> Dict[str, Any]:
        now = _now()
        with self._lock:
            jobs = list(self._jobs.values())
        return _stats(jobs, now)


def _stats(jobs: List[Dict[str, Any]], now: datetime) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1
    queued = [_parse(j["created_at"]) for j in jobs if j["status"] == "queued"]
    lost = [j["id"] for j in jobs if j["status"] in ("queued", "running") and j.get("lease_expires_at")
            and (now - _parse(j["lease_expires_at"])).total_seconds() > LOST_AFTER_SECONDS]
    return {"counts": counts,
            "oldest_queued_seconds": round((now - min(queued)).total_seconds(), 1) if queued else None,
            "lost_jobs": lost}


class SupabaseJobStore:
    """workflow_jobs / worker_heartbeats tables and the claim/renew functions (migration 008)."""

    kind = "supabase"

    def __init__(self, client):
        self.client = client

    def check(self) -> None:
        """Raises JobStoreError if the tables or functions are missing or the database is unreachable."""
        try:
            self.client.table("workflow_jobs").select("id").limit(1).execute()
            self.client.table("worker_heartbeats").select("worker_id").limit(1).execute()
        except Exception as exc:
            raise JobStoreError(f"Job tables not reachable (apply migration 008): {str(exc)[:300]}") from exc

    def enqueue(self, consultation_id, workflow_run_id, payload, max_attempts=DEFAULT_MAX_ATTEMPTS):
        res = self.client.table("workflow_jobs").insert({
            "consultation_id": consultation_id, "workflow_run_id": workflow_run_id, "payload": payload,
            "status": "queued", "attempt": 0, "max_attempts": max_attempts}).execute()
        if not res.data:
            raise JobStoreError("Job insert returned no row")
        return res.data[0]

    def claim(self, worker_id, lease_seconds=LEASE_SECONDS):
        res = self.client.rpc("claim_workflow_job", {"p_worker_id": worker_id,
                                                     "p_lease_seconds": lease_seconds}).execute()
        return res.data[0] if res.data else None

    def renew(self, job, worker_id, lease_seconds=LEASE_SECONDS):
        res = self.client.rpc("renew_workflow_job", {"p_job_id": job["id"], "p_worker_id": worker_id,
                                                     "p_attempt": job["attempt"],
                                                     "p_lease_seconds": lease_seconds}).execute()
        return bool(res.data)

    def _fenced(self, job, worker_id, fields):
        res = (self.client.table("workflow_jobs").update({**fields, "updated_at": _iso(_now())})
               .eq("id", job["id"]).eq("lease_owner", worker_id).eq("attempt", job["attempt"])
               .eq("status", "running").execute())
        return bool(res.data)

    def finish(self, job, worker_id, error=None, retry=False):
        if error and retry and job["attempt"] < job["max_attempts"]:
            return self._fenced(job, worker_id, {"status": "queued", "lease_owner": None,
                                                 "lease_expires_at": None, "last_error": error[:1000]})
        return self._fenced(job, worker_id, {"status": "failed" if error else "completed", "lease_owner": None,
                                             "lease_expires_at": None, "last_error": (error or None) and error[:1000],
                                             "finished_at": _iso(_now())})

    def release(self, job, worker_id):
        return self._fenced(job, worker_id, {"status": "queued", "attempt": job["attempt"] - 1,
                                             "lease_owner": None, "lease_expires_at": None})

    def reap_exhausted(self):
        now = _now()
        rows = (self.client.table("workflow_jobs").select("*").eq("status", "running")
                .lt("lease_expires_at", _iso(now)).execute().data or [])
        out = []
        for j in rows:
            if j["attempt"] < j["max_attempts"]:
                continue
            res = (self.client.table("workflow_jobs")
                   .update({"status": "failed", "lease_owner": None, "finished_at": _iso(now), "updated_at": _iso(now),
                            "last_error": (j.get("last_error") or "") + " Lease expired after the last attempt."})
                   .eq("id", j["id"]).eq("status", "running").eq("attempt", j["attempt"]).execute())
            if res.data:
                out.append(res.data[0])
        return out

    def get(self, job_id):
        res = self.client.table("workflow_jobs").select("*").eq("id", job_id).limit(1).execute()
        return res.data[0] if res.data else None

    def for_consultation(self, consultation_id):
        res = (self.client.table("workflow_jobs").select("*").eq("consultation_id", consultation_id)
               .order("created_at", desc=True).limit(1).execute())
        return res.data[0] if res.data else None

    def heartbeat(self, worker_id, current_job=None, info=None):
        self.client.table("worker_heartbeats").upsert({
            "worker_id": worker_id, "last_seen": _iso(_now()), "current_job": current_job,
            "info": info or {}}).execute()

    def heartbeats(self):
        return self.client.table("worker_heartbeats").select("*").execute().data or []

    def stats(self):
        rows = (self.client.table("workflow_jobs").select("id,status,created_at,lease_expires_at")
                .in_("status", ["queued", "running"]).execute().data or [])
        done = {}
        for status in ("completed", "failed"):
            res = self.client.table("workflow_jobs").select("id", count="exact").eq("status", status).limit(1).execute()
            done[status] = res.count or 0
        out = _stats(rows, _now())
        out["counts"].update(done)
        return out


def latest_heartbeat_age(store) -> Optional[float]:
    """Seconds since the most recent worker heartbeat, or None if no worker ever reported."""
    beats = [_parse(h.get("last_seen")) for h in store.heartbeats() if h.get("last_seen")]
    return round((_now() - max(beats)).total_seconds(), 1) if beats else None


_store = None
_store_lock = threading.Lock()


def get_job_store():
    """The process's job store: Supabase when the database is configured, else in memory.

    With WORKER_MODE=external the store must be the shared database; JobStoreError is
    raised instead of falling back to memory.
    """
    global _store
    with _store_lock:
        if _store is not None:
            return _store
        import os
        from api.config import get_settings
        settings = get_settings()
        external = os.getenv("WORKER_MODE", "inline").strip().lower() == "external"
        if settings.is_supabase_configured:
            try:
                from supabase import create_client
                store = SupabaseJobStore(create_client(settings.SUPABASE_URL, settings.SUPABASE_SERVICE_ROLE_KEY))
                store.check()
                _store = store
                logger.info("Job queue: Supabase workflow_jobs table.")
                return _store
            except Exception as exc:
                if external:
                    raise JobStoreError(f"WORKER_MODE=external needs the shared job table: {exc}") from exc
                logger.warning(f"Job queue: database table not available ({str(exc)[:200]}); using memory. "
                               "Jobs do not survive a restart in this mode.")
        elif external:
            raise JobStoreError("WORKER_MODE=external needs Supabase (SUPABASE_URL and key) for the shared job table.")
        _store = InMemoryJobStore()
        return _store


def reset_job_store_for_tests(store=None) -> None:
    global _store
    with _store_lock:
        _store = store
