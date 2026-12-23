"""/health and /ready, upload limits, recording length limit, LLM time budget and circuit breaker,
and startup recovery leaving queued jobs to the queue (docs/reliability.md)."""
import io
import math
import struct
import time
import uuid
import wave

import pytest
from fastapi.testclient import TestClient

import api.main as main
import api.routes.consultations as routes
from api.main import app
from api.reliability import RateLimiter
from api.repositories.consultation_repository import ConsultationRepository
from api.repositories.workflow_repository import WorkflowRepository
from src import llm_breaker
from src import llm_client as llm
from src.workflow import worker as worker_mod
from src.workflow.job_queue import InMemoryJobStore
from src.workflow.orchestrator import WorkflowOrchestrator
from src.workflow.worker import BackgroundWorker

client = TestClient(app)


@pytest.fixture(autouse=True)
def _fresh_health_and_breakers():
    main._HEALTH_CACHE.update(at=0.0, body=None, code=200)
    llm_breaker.reset_breakers()
    yield
    main._HEALTH_CACHE.update(at=0.0, body=None, code=200)
    llm_breaker.reset_breakers()


def _use_worker(monkeypatch, mode="inline"):
    w = BackgroundWorker(orchestrator=object.__new__(WorkflowOrchestrator), store=InMemoryJobStore(), mode=mode)
    monkeypatch.setattr(worker_mod, "get_background_worker", lambda: w)
    return w


# ---------------------------------------------------------------- /health and /ready

def test_ready_answers_when_the_database_does():
    r = client.get("/ready")
    assert r.status_code == 200 and r.json()["ready"] is True


def test_health_is_down_when_the_external_worker_never_reported(monkeypatch):
    _use_worker(monkeypatch, mode="external")
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "down" and body["worker"]["state"] == "missing"
    assert "no worker has reported" in body["problems"]


def test_health_is_down_when_the_worker_heartbeat_is_stale(monkeypatch):
    w = _use_worker(monkeypatch, mode="external")
    w.store.heartbeat("worker-1")
    w.store._heartbeats["worker-1"]["last_seen"] = "2000-01-01T00:00:00+00:00"
    r = client.get("/health")
    assert r.status_code == 503 and r.json()["worker"]["state"] == "stale"


def test_health_is_ok_with_a_fresh_heartbeat_and_reports_the_queue(monkeypatch):
    w = _use_worker(monkeypatch, mode="external")
    w.store.heartbeat("worker-1")
    w.store.enqueue("c1", "w1", {})
    r = client.get("/health")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok"
    assert body["worker"]["state"] == "ok" and body["jobs"]["counts"] == {"queued": 1}
    assert body["jobs"]["lost_jobs"] == 0 and body["database"]["ok"] is True
    assert "used_percent" in body["disk"]


def test_health_is_degraded_while_an_llm_circuit_is_open(monkeypatch):
    w = _use_worker(monkeypatch, mode="external")
    w.store.heartbeat("worker-1")
    b = llm_breaker.breaker_for("groq/some-model")
    for _ in range(5):
        b.record_failure()
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "degraded"
    assert any("circuit open" in p for p in r.json()["problems"])


# ---------------------------------------------------------------- uploads

def _wav_bytes(seconds=2.0, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 220 * i / rate)))
                               for i in range(int(seconds * rate))))
    return buf.getvalue()


def test_upload_rate_limit_answers_429_with_retry_after(monkeypatch):
    monkeypatch.setattr(routes, "upload_limiter", RateLimiter(limit=2, window=60))
    codes = [client.post("/api/v1/consultations/process",
                         files={"file": (f"x{i}.txt", io.BytesIO(b"x"), "text/plain")}).status_code
             for i in range(3)]
    assert codes[:2] == [415, 415] and codes[2] == 429
    r = client.post("/api/v1/consultations/process", files={"file": ("y.txt", io.BytesIO(b"x"), "text/plain")})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert r.json()["error"]["code"] == "TOO_MANY_UPLOADS"


def test_upload_refused_with_507_when_the_disk_is_nearly_full(monkeypatch, tmp_path):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(routes, "disk_full", lambda path, needed_bytes=0: {"path": str(path), "used_percent": 97.0,
                                                                          "free_mb": 10})
    r = client.post("/api/v1/consultations/process",
                    files={"file": ("a.wav", io.BytesIO(_wav_bytes(0.5)), "audio/wav")})
    assert r.status_code == 507 and r.json()["error"]["code"] == "INSUFFICIENT_STORAGE"
    assert list(tmp_path.iterdir()) == []


def test_a_refused_upload_leaves_no_file_behind(monkeypatch, tmp_path):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    r = client.post("/api/v1/consultations/process", files={"file": ("empty.wav", io.BytesIO(b""), "audio/wav")})
    assert r.status_code == 400
    assert [p for p in tmp_path.iterdir() if p.name.startswith("postvisit_upload_")] == []


def test_a_queued_upload_waits_in_upload_dir_for_the_worker(monkeypatch, tmp_path):
    from api.services.consultation_service import get_consultation_service
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    svc = get_consultation_service()
    queued = []
    monkeypatch.setattr(svc.worker, "enqueue", lambda **kw: queued.append(kw))
    app.dependency_overrides[routes.get_consultation_service] = lambda: svc
    try:
        r = client.post("/api/v1/consultations/process",
                        files={"file": ("a.wav", io.BytesIO(_wav_bytes(0.5)), "audio/wav")})
    finally:
        app.dependency_overrides.pop(routes.get_consultation_service, None)
    assert r.status_code == 200
    media = queued[0]["media_path"]
    assert media.startswith(str(tmp_path)) and (tmp_path / media.split(str(tmp_path))[1].lstrip("\\/")).exists()


# ---------------------------------------------------------------- recording length

def test_a_recording_over_the_limit_fails_before_speech_recognition(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_AUDIO_MINUTES", "0.01")  # 0.6 s
    media = tmp_path / "long.wav"
    media.write_bytes(_wav_bytes(2.0))
    c_repo, w_repo = ConsultationRepository(), WorkflowRepository()
    cid = str(uuid.uuid4())
    c_repo.create(consultation_id=cid, original_filename="long.wav", media_type="audio/wav")
    run = w_repo.create_workflow_run(consultation_id=cid, workflow_version="1.0.0", metadata={})
    stages = []
    orch = WorkflowOrchestrator(workflow_repo=w_repo, consultation_repo=c_repo)
    out = orch.execute_workflow(cid, run["id"], str(media), "long.wav", "audio/wav", "en",
                                on_stage=lambda s, secs=None: stages.append((s, secs)))
    assert out["status"] == "failed"
    row = c_repo.get_by_id(cid)
    assert row["status"] == "failed" and row["error_code"] == "AUDIO_TOO_LONG"
    assert [s for s, _ in stages] == ["VALIDATING_INPUT", "PROCESSING_AUDIO", "PROCESSING_AUDIO"]
    assert stages[-1][1] == pytest.approx(2.0, abs=0.05)  # the length reaches the runner's stage timeout


# ---------------------------------------------------------------- LLM chain: time budget and breaker

class FakeLLM:
    def __init__(self, name, behaviour):
        self.provider, self.model, self.behaviour, self.calls = name, "m", behaviour, 0

    def generate_json(self, system_prompt, user_prompt, timeout_cap=None, **kw):
        self.calls += 1
        if self.behaviour == "hang":
            time.sleep(timeout_cap)
            raise TimeoutError(f"Timed out after {timeout_cap:.1f}s")
        if self.behaviour == "error":
            raise RuntimeError("503 from provider")
        return {"ok": self.provider}


def test_when_every_provider_hangs_the_chain_gives_up_within_its_budget(monkeypatch):
    monkeypatch.setattr(llm, "MIN_PROVIDER_SECONDS", 0.05)
    a, b = FakeLLM("primary", "hang"), FakeLLM("backup", "hang")
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as err:
        llm.LLMProviderChain([a, b]).generate_json_with_meta("s", "u", budget_seconds=0.4)
    assert time.monotonic() - t0 < 1.0
    assert a.calls == 1 and b.calls == 0 and "budget" in str(err.value)


def test_a_provider_whose_circuit_is_open_is_skipped_at_once():
    a, b = FakeLLM("primary", "error"), FakeLLM("backup", "ok")
    chain = llm.LLMProviderChain([a, b])
    for _ in range(5):
        data, meta = chain.generate_json_with_meta("s", "u")
        assert data == {"ok": "backup"}
    assert a.calls == 5
    data, meta = chain.generate_json_with_meta("s", "u")
    assert a.calls == 5 and data == {"ok": "backup"}
    assert meta["failed_providers"][0]["error"].startswith("skipped: circuit open")


def test_the_summary_agent_falls_back_when_all_providers_are_skipped(monkeypatch):
    for name in ("primary/m", "backup/m"):
        b = llm_breaker.breaker_for(name)
        for _ in range(5):
            b.record_failure()
    a, b = FakeLLM("primary", "ok"), FakeLLM("backup", "ok")
    with pytest.raises(RuntimeError, match="circuit open"):
        llm.LLMProviderChain([a, b]).generate_json_with_meta("s", "u")
    assert a.calls == 0 and b.calls == 0


# ---------------------------------------------------------------- startup recovery and the queue

def _interrupted_run():
    c_repo, w_repo = ConsultationRepository(), WorkflowRepository()
    cid = str(uuid.uuid4())
    c_repo.create(consultation_id=cid, original_filename="a.wav", media_type="audio/wav")
    run = w_repo.create_workflow_run(consultation_id=cid, workflow_version="1.0.0", metadata={})
    w_repo.update_workflow_run_status(workflow_run_id=run["id"], status="TRANSCRIBING", current_step="TRANSCRIBING")
    return WorkflowOrchestrator(workflow_repo=w_repo, consultation_repo=c_repo), c_repo, cid


def test_startup_recovery_leaves_a_queued_job_to_be_resumed():
    orch, c_repo, cid = _interrupted_run()
    w = BackgroundWorker(orchestrator=orch, store=InMemoryJobStore(), mode="external")
    w.store.enqueue(cid, "run", {})
    w.startup()
    assert c_repo.get_by_id(cid)["status"] != "failed"


def test_startup_recovery_fails_an_interrupted_run_that_has_no_job():
    orch, c_repo, cid = _interrupted_run()
    w = BackgroundWorker(orchestrator=orch, store=InMemoryJobStore(), mode="external")
    w.startup()
    row = c_repo.get_by_id(cid)
    assert row["status"] == "failed" and row["error_code"] == "WORKER_RESTARTED"
