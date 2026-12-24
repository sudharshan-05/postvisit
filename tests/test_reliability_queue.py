"""Durable job queue, worker loop, LLM circuit breaker and upload limits (docs/reliability.md)."""
import threading
import time
from pathlib import Path

import pytest

from api.reliability import RateLimiter
from src.llm_breaker import CircuitBreaker
from src.workflow import job_runner as jr
from src.workflow.job_queue import InMemoryJobStore
from src.workflow.job_runner import JobRunner


# ---------------------------------------------------------------- the queue

def _job(store, n=1):
    return [store.enqueue(f"c{i}", f"w{i}", {"media_path": f"/x/{i}.wav"}) for i in range(n)]


def test_a_job_is_claimed_once_and_completed():
    store = InMemoryJobStore()
    _job(store)
    job = store.claim("A", 60)
    assert job["status"] == "running" and job["attempt"] == 1 and job["lease_owner"] == "A"
    assert store.claim("B", 60) is None  # nobody else gets it while the lease holds
    assert store.renew(job, "A", 60)
    assert store.finish(job, "A")
    assert store.get(job["id"])["status"] == "completed"


def test_two_workers_claiming_at_once_never_share_a_job():
    store = InMemoryJobStore()
    _job(store, 40)
    claimed, lock = [], threading.Lock()

    def worker(name):
        while (j := store.claim(name, 60)) is not None:
            with lock:
                claimed.append(j["id"])

    threads = [threading.Thread(target=worker, args=(f"W{i}",)) for i in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(claimed) == 40 and len(set(claimed)) == 40


def test_an_expired_lease_lets_another_worker_resume_and_fences_the_old_one():
    store = InMemoryJobStore()
    _job(store)
    first = store.claim("dead-worker", 0)  # lease expires at once: the worker "died"
    time.sleep(0.01)
    second = store.claim("B", 60)
    assert second["id"] == first["id"] and second["attempt"] == 2 and second["lease_owner"] == "B"
    # The dead worker coming back cannot renew or overwrite the result.
    assert not store.renew(first, "dead-worker", 60)
    assert not store.finish(first, "dead-worker", error="late")
    assert store.finish(second, "B")
    assert store.get(first["id"])["status"] == "completed"


def test_failures_are_retried_up_to_max_attempts_then_failed():
    store = InMemoryJobStore()
    _job(store)
    for attempt in (1, 2, 3):
        job = store.claim("A", 60)
        assert job["attempt"] == attempt
        store.finish(job, "A", error="boom", retry=True)
    assert store.get(job["id"])["status"] == "failed"
    assert store.claim("A", 60) is None


def test_a_job_lost_on_its_last_attempt_is_reaped_as_failed():
    store = InMemoryJobStore()
    store.enqueue("c", "w", {}, max_attempts=1)
    store.claim("dead", 0)
    time.sleep(0.01)
    assert store.claim("B", 60) is None
    [reaped] = store.reap_exhausted()
    assert reaped["status"] == "failed" and "Lease expired" in reaped["last_error"]


def test_release_gives_the_job_back_without_using_an_attempt():
    store = InMemoryJobStore()
    _job(store)
    job = store.claim("A", 60)
    assert store.release(job, "A")
    assert store.claim("B", 60)["attempt"] == 1


# ---------------------------------------------------------------- the worker loop

class FakeRepo:
    def __init__(self):
        self.failed = {}
        self.is_connected = False

    def update_failed(self, consultation_id, error_code, error_message):
        self.failed[consultation_id] = error_code

    def get_by_id(self, cid):
        return {}

    def update_workflow_run_status(self, **kw):
        pass


class FakeOrchestrator:
    """Stands in for the workflow: blocks, raises, or finishes, and reports stages."""

    def __init__(self, behaviour="ok", gate=None):
        self.behaviour, self.gate = behaviour, gate
        self.calls = []
        self.consultation_repo = FakeRepo()
        self.workflow_repo = FakeRepo()

    def execute_workflow(self, consultation_id, workflow_run_id, media_path, original_filename, media_type,
                         language, on_stage=None):
        self.calls.append(consultation_id)
        if on_stage:
            on_stage("TRANSCRIBING", 10.0)
        if self.gate is not None:
            self.gate.wait(10)
        if self.behaviour == "raise":
            raise RuntimeError("asr crashed")
        if self.behaviour == "refuse":
            return {"status": "failed", "error": "The recording is 45 minutes long; the limit is 30 minutes."}
        return {"status": "pending_doctor_review"}


def _wait(cond, seconds=5.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _upload(tmp_path):
    folder = tmp_path / "postvisit_upload_x"
    folder.mkdir()
    media = folder / "upload.wav"
    media.write_bytes(b"RIFF")
    return media


def test_runner_processes_a_job_and_removes_the_upload(tmp_path):
    store, orch = InMemoryJobStore(), FakeOrchestrator()
    media = _upload(tmp_path)
    job = store.enqueue("c1", "w1", {"media_path": str(media), "language": "en"})
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05, heartbeat_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "completed")
    runner.stop(1)
    assert orch.calls == ["c1"] and not media.parent.exists()
    assert store.heartbeats() and store.heartbeats()[0]["info"]["mode"] == "inline"


def test_a_crashing_job_is_retried_then_the_consultation_is_marked_failed(tmp_path):
    store, orch = InMemoryJobStore(), FakeOrchestrator("raise")
    job = store.enqueue("c2", "w2", {"media_path": str(_upload(tmp_path))})
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "failed")
    runner.stop(1)
    assert len(orch.calls) == 3 and orch.consultation_repo.failed == {"c2": "WORKER_CRASH"}


def test_an_input_the_workflow_refused_is_not_retried(tmp_path):
    store, orch = InMemoryJobStore(), FakeOrchestrator("refuse")
    job = store.enqueue("c8", "w8", {"media_path": str(_upload(tmp_path))})
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "failed")
    runner.stop(1)
    row = store.get(job["id"])
    assert len(orch.calls) == 1 and row["attempt"] == 1 and "limit is 30 minutes" in row["last_error"]


def test_a_job_whose_worker_died_is_resumed_by_another_worker(tmp_path):
    store = InMemoryJobStore()
    job = store.enqueue("c3", "w3", {"media_path": str(_upload(tmp_path))})
    store.claim("killed-worker", 1)  # claimed, then the process was killed: no renewals
    orch = FakeOrchestrator()
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "completed", 5)
    runner.stop(1)
    assert store.get(job["id"])["attempt"] == 2 and orch.calls == ["c3"]


def test_graceful_stop_waits_for_the_job_then_leaves_it_to_be_retried(tmp_path):
    store, gate = InMemoryJobStore(), threading.Event()
    job = store.enqueue("c4", "w4", {"media_path": str(_upload(tmp_path))})
    orch = FakeOrchestrator(gate=gate)
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05, lease_seconds=1)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "running")
    t0 = time.monotonic()
    left = runner.stop(deadline_seconds=0.3)
    assert left == [job["id"]] and time.monotonic() - t0 < 2
    # The lease is still held (renewed while running); no new job was claimed meanwhile.
    assert store.get(job["id"])["status"] == "running"
    gate.set()
    # Had the process exited, the lease would expire and another worker would claim it again.


def test_jobs_in_hand_are_finished_when_the_deadline_allows(tmp_path):
    store, gate = InMemoryJobStore(), threading.Event()
    job = store.enqueue("c5", "w5", {"media_path": str(_upload(tmp_path))})
    runner = JobRunner(store, lambda: FakeOrchestrator(gate=gate), poll_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "running")
    threading.Timer(0.2, gate.set).start()
    assert runner.stop(deadline_seconds=5) == []
    assert store.get(job["id"])["status"] == "completed"


def test_a_stage_past_its_timeout_stops_lease_renewal(tmp_path, monkeypatch):
    monkeypatch.setitem(jr.STAGE_TIMEOUTS, "TRANSCRIBING", 0.1)
    monkeypatch.setattr(jr, "TRANSCRIBE_SECONDS_PER_AUDIO_SECOND", 0.0)
    store, gate = InMemoryJobStore(), threading.Event()
    job = store.enqueue("c6", "w6", {"media_path": str(_upload(tmp_path))})
    runner = JobRunner(store, lambda: FakeOrchestrator(gate=gate), poll_seconds=0.05, lease_seconds=1)
    runner.start()
    assert _wait(lambda: any(r.timed_out for r in list(runner._running.values())), 5)
    gate.set()
    runner.stop(2)


def test_missing_media_fails_the_consultation_without_retrying(tmp_path):
    store, orch = InMemoryJobStore(), FakeOrchestrator()
    job = store.enqueue("c7", "w7", {"media_path": str(tmp_path / "gone.wav")})
    runner = JobRunner(store, lambda: orch, poll_seconds=0.05)
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "failed")
    runner.stop(1)
    assert orch.calls == [] and orch.consultation_repo.failed == {"c7": "MEDIA_MISSING"}


def test_stage_timeout_grows_with_audio_length():
    assert jr.stage_timeout("TRANSCRIBING", 600) > jr.stage_timeout("TRANSCRIBING", 60)
    assert jr.stage_timeout("EXTRACTING_MEDICAL_DATA", 600) == jr.STAGE_TIMEOUTS["EXTRACTING_MEDICAL_DATA"]


# ---------------------------------------------------------------- breaker and rate limit

class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_breaker_opens_after_five_failures_and_lets_one_trial_through_later():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=5, window_seconds=60, open_seconds=60, clock=clock)
    for _ in range(4):
        b.record_failure()
    assert b.allow() and b.state == "closed"
    b.record_failure()
    assert b.state == "open" and not b.allow()
    clock.t = 61
    assert b.state == "half_open" and b.allow() and not b.allow()  # one trial only
    b.record_failure()
    assert b.state == "open"
    clock.t = 122
    assert b.allow()
    b.record_success()
    assert b.state == "closed" and b.allow()


def test_failures_spread_out_do_not_open_the_breaker():
    clock = Clock()
    b = CircuitBreaker(failure_threshold=5, window_seconds=60, open_seconds=60, clock=clock)
    for i in range(10):
        clock.t = i * 20.0
        b.record_failure()
    assert b.state == "closed"


def test_upload_rate_limit_per_user():
    clock = Clock()
    rl = RateLimiter(limit=10, window=60, clock=clock)
    assert all(rl.check("dr1")[0] for _ in range(10))
    ok, wait = rl.check("dr1")
    assert not ok and 1 <= wait <= 61
    assert rl.check("dr2")[0]  # per user
    clock.t = 61
    assert rl.check("dr1")[0]


def test_the_lease_is_renewed_once_per_third_of_the_lease_not_on_every_tick(tmp_path):
    store, gate = InMemoryJobStore(), threading.Event()
    renewals = []
    real_renew = store.renew
    store.renew = lambda job, worker, seconds: renewals.append(time.monotonic()) or real_renew(job, worker, seconds)
    job = store.enqueue("c9", "w9", {"media_path": str(_upload(tmp_path))})
    runner = JobRunner(store, lambda: FakeOrchestrator(gate=gate), poll_seconds=0.05, lease_seconds=3)
    runner.tick_seconds = 0.05  # 20 ticks a second, renewal due every 1 s
    runner.start()
    assert _wait(lambda: store.get(job["id"])["status"] == "running")
    time.sleep(1.6)
    gate.set()
    runner.stop(2)
    assert len(renewals) == 1  # at about 1 s; renewing on every tick would be about 30
