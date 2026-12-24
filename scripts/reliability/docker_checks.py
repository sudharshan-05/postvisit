"""
Checks of the Docker stack (docker-compose.yml: proxy -> api -> Supabase <- worker).

Run after `docker compose up -d` with the live Supabase project (migrations 001-008).
Everything goes through the proxy on http://localhost, with a signed doctor token, as a
browser would (the stack runs with APP_ENV=production: no test headers).

Checks
  health    /ready and /health through the proxy: database, worker heartbeat, models.
  upload    the synthetic consultation uploaded: time to a record ready for review.
  live      the 2-minute clip sent as a live recording in 5 s pieces at real-time pace:
            time from Stop to a record ready.
  kill      `docker kill` the worker container while it transcribes. Docker restarts it
            (restart: unless-stopped); the job's lease expires and it is claimed again.
            Repeated; counts lost jobs.
  stop      `docker compose stop worker` (SIGTERM) while it transcribes: the job in hand
            gets 120 s to finish. Then the worker is started again.

Usage
  python scripts/reliability/docker_checks.py --checks health,upload,live,kill,stop --repeats 3

Writes reports/reliability/docker_stack.json. Audio is synthetic (fixtures/synthetic).
"""

import argparse
import json
import math
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "reliability"))
sys.path.insert(0, str(ROOT / "scripts" / "latency"))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")  # the token must be signed with the same SUPABASE_JWT_SECRET the api has

from api.auth import create_test_jwt  # noqa: E402
import fault_tests  # noqa: E402
import measure_latency  # noqa: E402

BASE = "http://localhost"
OUT = ROOT / "reports" / "reliability" / "docker_stack.json"
WORKER = "postvisit-worker-1"
READY = {"pending_doctor_review", "needs_review", "completed"}
TERMINAL = READY | {"failed"}


def client() -> httpx.Client:
    token = create_test_jwt(role="doctor", user_id="dr-docker-check", email="dr.docker@postvisit.invalid",
                            expires_in_seconds=4 * 3600)
    return httpx.Client(base_url=BASE, headers={"Authorization": f"Bearer {token}"}, timeout=120)


def docker(*args, timeout=200) -> str:
    # UTF-8: worker logs hold Tamil text, which the Windows code page cannot decode.
    out = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=timeout, cwd=str(ROOT)).stdout
    return (out or "").strip()


def status(c: httpx.Client, cid: str) -> str:
    try:
        r = c.get(f"/api/v1/consultations/{cid}")
        return r.json().get("status") if r.status_code == 200 else f"http_{r.status_code}"
    except httpx.HTTPError:
        return "unreachable"


def wait_for(c, cid, statuses, seconds):
    t0 = time.perf_counter()
    s = None
    while time.perf_counter() - t0 < seconds:
        s = status(c, cid)
        if s in statuses:
            return s, round(time.perf_counter() - t0, 1)
        time.sleep(1.0)
    return s, None


def upload(c, path: Path) -> str:
    with open(path, "rb") as fh:
        r = c.post("/api/v1/consultations/process", files={"file": (path.name, fh, "audio/wav")},
                   data={"language": "en", "patient_id": "PT-DOCKER"})
    r.raise_for_status()
    return r.json()["consultation_id"]


def worker_info() -> dict:
    raw = docker("inspect", WORKER, "--format", "{{.State.Status}}|{{.RestartCount}}|{{.State.StartedAt}}")
    st, restarts, started = (raw.split("|") + ["", "", ""])[:3]
    return {"state": st, "restart_count": int(restarts or 0), "started_at": started}


def wait_worker_healthy(seconds=900) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        if docker("inspect", WORKER, "--format", "{{.State.Health.Status}}") == "healthy":
            return round(time.perf_counter() - t0, 1)
        time.sleep(2)
    raise TimeoutError("worker container never became healthy")


# ------------------------------------------------------------------ checks

def check_health(c, args):
    ready = c.get("/ready")
    health = c.get("/health")
    body = health.json()
    return {"ready_http": ready.status_code, "health_http": health.status_code, "status": body.get("status"),
            "database_ok": (body.get("database") or {}).get("ok"), "worker": body.get("worker"),
            "jobs": body.get("jobs"), "problems": body.get("problems"),
            "containers": docker("compose", "ps", "--format", "{{.Service}}: {{.Status}}").splitlines()}


def check_upload(c, args):
    t0 = time.perf_counter()
    cid = upload(c, fault_tests.FIXTURE)
    final, _ = wait_for(c, cid, TERMINAL, 900)
    return {"final_status": final, "audio_seconds": 62.5, "upload_to_ready_seconds": round(time.perf_counter() - t0, 1)}


def check_live(c, args):
    data = measure_latency.clip_webm().read_bytes()
    audio_seconds = 125.0
    pieces = math.ceil(audio_seconds / 5.0)
    size = math.ceil(len(data) / pieces)
    r = c.post("/api/v1/consultations/live", data={"language": "en", "extension": ".webm", "patient_id": "PT-DOCKER"})
    r.raise_for_status()
    sid = r.json()["session_id"]
    start = time.perf_counter()
    for i in range(pieces):
        time.sleep(max(0.0, start + (i + 1) * 5.0 - time.perf_counter()))
        c.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": i},
               content=data[i * size:(i + 1) * size]).raise_for_status()
    heard = c.get(f"/api/v1/consultations/live/{sid}").json()["transcribed_seconds"]
    stop = time.perf_counter()
    r = c.post(f"/api/v1/consultations/live/{sid}/finish", json={"last_seq": pieces - 1})
    r.raise_for_status()
    final, _ = wait_for(c, r.json()["consultation_id"], TERMINAL, 900)
    return {"final_status": final, "audio_seconds": audio_seconds, "transcribed_when_stopped_seconds": heard,
            "stop_to_ready_seconds": round(time.perf_counter() - stop, 1)}


def check_kill(c, args):
    runs = []
    for _ in range(args.repeats):
        cid = upload(c, fault_tests.two_minute_clip())
        seen, _ = wait_for(c, cid, {"transcribing"} | TERMINAL, 300)
        before = worker_info()
        t0 = time.perf_counter()
        docker("kill", WORKER)
        # restart: unless-stopped restarts a container whose process died. Docker may count
        # `docker kill` as a manual stop and leave it down: then start it as an operator would.
        while time.perf_counter() - t0 < 20 and worker_info()["restart_count"] == before["restart_count"]:
            time.sleep(1)
        by_docker = worker_info()["restart_count"] > before["restart_count"]
        if not by_docker:
            docker("start", WORKER)
        restarted_after = round(time.perf_counter() - t0, 1)
        final, _ = wait_for(c, cid, TERMINAL, 900)
        runs.append({"status_when_killed": seen, "restarted_by": "docker restart policy" if by_docker else "docker start",
                     "seconds_until_restarted": restarted_after,
                     "final_status": final, "seconds_from_kill_to_final": round(time.perf_counter() - t0, 1),
                     "lost": final not in READY})
        wait_worker_healthy()
    return {"runs": runs, "jobs_lost": sum(1 for r in runs if r["lost"]), "jobs": len(runs)}


def check_stop(c, args):
    runs = []
    for _ in range(args.repeats):
        cid = upload(c, fault_tests.FIXTURE)
        seen, _ = wait_for(c, cid, {"transcribing"} | TERMINAL, 300)
        t0 = time.perf_counter()
        try:
            docker("compose", "stop", "worker", timeout=200)
            exit_s = round(time.perf_counter() - t0, 1)
            status_at_exit = status(c, cid)
            logs = docker("compose", "logs", "--since", "5m", "worker", timeout=60)
        finally:
            docker("compose", "start", "worker")  # never leave the stack without its worker
        final, _ = wait_for(c, cid, TERMINAL, 900)
        runs.append({"status_when_stopped": seen, "worker_exit_seconds": exit_s,
                     "status_when_worker_exited": status_at_exit,
                     "log_says_job_finished_before_exit": "Worker exiting." in logs and "to be retried" not in logs,
                     "final_status": final, "lost": final not in READY})
        wait_worker_healthy()
    return {"runs": runs, "jobs_lost": sum(1 for r in runs if r["lost"]), "jobs": len(runs)}


CHECKS = {"health": check_health, "upload": check_upload, "live": check_live, "kill": check_kill, "stop": check_stop}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--checks", default="health,upload,live,kill,stop")
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()
    report = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"results": {}}
    report.update(stack="docker compose (proxy, api, worker); live Supabase; APP_ENV=production",
                  hardware=measure_latency.hardware(),
                  docker_server=docker("version", "--format", "{{.Server.Version}}"),
                  docker_memory_gb=round(int(docker("info", "--format", "{{.MemTotal}}") or 0) / 2**30, 1))
    with client() as c:
        for name in [s.strip() for s in args.checks.split(",") if s.strip()]:
            print(f"--- {name}", flush=True)
            try:
                report["results"][name] = CHECKS[name](c, args)
            except Exception as exc:  # recorded: one broken check must not hide the others
                report["results"][name] = {"error": f"{type(exc).__name__}: {exc}"}
            report["results"][name]["measured_at"] = datetime.now(timezone.utc).isoformat()
            print(json.dumps(report["results"][name], indent=1)[:2500], flush=True)
            OUT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"-> {OUT}")


if __name__ == "__main__":
    main()
