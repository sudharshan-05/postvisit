"""
Fault-injection and load tests for the reliability design (docs/reliability.md).

Runs the real API (uvicorn) as a separate process, and in --mode split a separate
worker process, then injects one fault per scenario and records what happened.
Same script before and after the changes, so the numbers are comparable.

Scenarios
  latency        50 read requests while idle, then 50 while a 2-minute recording is
                 processed: p50 / p95 / max response time.
  llm_outage     the primary LLM hangs (a local server that accepts and never answers):
                 time from upload to a record ready for review, and which model made it;
                 then all LLMs hang: same, plus time to a patient summary.
  worker_kill    hard-kill the process running the worker while it transcribes, start it
                 again, and see whether the consultation finishes, is marked for review,
                 or is lost.
  graceful_stop  ask the worker process to stop (Ctrl+Break on Windows, SIGTERM in
                 Docker) while it transcribes; record whether the job finished, and
                 what happened to it after a restart.

Usage
  python scripts/reliability/fault_tests.py --label baseline --mode inline --in-memory
  python scripts/reliability/fault_tests.py --label after_split --mode split

--in-memory keeps records in each process's memory (no database): fine for inline
mode; split mode needs the shared database (Supabase with migrations 007 and 008).

Writes reports/reliability/<label>.json; process logs go to reports/reliability/logs/.
Audio is a synthetic clip (fixtures/synthetic), repeated to make 2 minutes.
"""

import argparse
import json
import os
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "reports" / "reliability"
LOGS = OUT / "logs"
PY = sys.executable
API_PORT = 8765
HANG_PORT = 8799
BASE = f"http://127.0.0.1:{API_PORT}"
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_reliability", "X-Doctor-Name": "Dr. Reliability"}
TERMINAL = {"pending_doctor_review", "completed", "failed", "needs_review"}
FIXTURE = ROOT / "fixtures" / "synthetic" / "english_consult_01.wav"
# Where the API and worker processes run from (--code-root): another checkout, e.g. a git
# worktree of the previous commit, measures the old code with this same script.
CODE_ROOT = ROOT


# ------------------------------------------------------------------ helpers

def two_minute_clip() -> Path:
    """The synthetic English consultation repeated to at least 120 seconds."""
    target = OUT / "audio_2min.wav"
    if target.exists():
        return target
    with wave.open(str(FIXTURE), "rb") as src:
        params, frames = src.getparams(), src.readframes(src.getnframes())
    seconds = params.nframes / params.framerate
    repeats = max(1, int(-(-120 // seconds)))
    OUT.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target), "wb") as dst:
        dst.setparams(params)
        for _ in range(repeats):
            dst.writeframes(frames)
    return target


class HangServer:
    """Accepts connections and never answers: an LLM provider that hangs."""

    def __init__(self, port: int):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(50)
        self.conns = []
        self.hits = 0
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            self.conns.append(conn)  # kept open, never answered

    def close(self):
        for c in self.conns:
            try:
                c.close()
            except OSError:
                pass
        self.sock.close()


class Stack:
    """The API process, and in split mode a worker process, with one set of env overrides."""

    def __init__(self, mode: str, in_memory: bool, env_overrides: dict, tag: str):
        self.mode, self.in_memory, self.tag = mode, in_memory, tag
        self.env = dict(os.environ)
        self.env.update({"APP_ENV": "test", "PYTHONIOENCODING": "utf-8"})
        if in_memory:
            self.env.update({"SUPABASE_URL": "", "SUPABASE_SERVICE_ROLE_KEY": ""})
        self.env["WORKER_MODE"] = "external" if mode == "split" else "inline"
        self.env.update(env_overrides)
        self.api = None
        self.worker = None
        LOGS.mkdir(parents=True, exist_ok=True)

    def _spawn(self, name, args):
        log = open(LOGS / f"{self.tag}_{name}.log", "ab")
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        return subprocess.Popen(args, cwd=str(CODE_ROOT), env=self.env, stdout=log, stderr=subprocess.STDOUT,
                                creationflags=flags, start_new_session=(os.name != "nt"))

    def start_api(self):
        self.api = self._spawn("api", [PY, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1",
                                       "--port", str(API_PORT), "--log-level", "warning"])
        wait_until(lambda: get("/ready", ok=(200, 503)) is not None or get("/health", ok=(200, 503)) is not None,
                   120, "API did not start")

    def start_worker(self):
        if self.mode == "split":
            self.worker = self._spawn("worker", [PY, "-m", "src.workflow.worker_main"])

    def start(self):
        self.start_api()
        self.start_worker()

    def worker_process(self):
        return self.worker if self.mode == "split" else self.api

    def restart_worker_side(self):
        if self.mode == "split":
            self.start_worker()
        else:
            self.start_api()

    def stop(self):
        for p in (self.worker, self.api):
            if p and p.poll() is None:
                p.kill()
                p.wait(timeout=30)


def get(path, ok=(200,), timeout=10.0):
    try:
        r = httpx.get(BASE + path, headers=DOCTOR, timeout=timeout)
        return r if r.status_code in ok else None
    except httpx.HTTPError:
        return None


def wait_until(cond, seconds, message):
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        if cond():
            return time.perf_counter() - t0
        time.sleep(0.5)
    raise TimeoutError(message)


def upload(path: Path, language="en") -> str:
    with open(path, "rb") as f:
        r = httpx.post(BASE + "/api/v1/consultations/process", headers=DOCTOR, timeout=120,
                       files={"file": (path.name, f, "audio/wav")},
                       data={"language": language, "patient_id": "PT-RELIABILITY"})
    r.raise_for_status()
    return r.json()["consultation_id"]


def status_of(cid):
    r = get(f"/api/v1/consultations/{cid}", ok=(200, 404))
    if r is None:
        return "api_unreachable"
    if r.status_code == 404:
        return "not_found"
    body = r.json()
    return body.get("status") or "unknown"


def wait_status(cid, statuses, seconds):
    t0 = time.perf_counter()
    last = None
    while time.perf_counter() - t0 < seconds:
        last = status_of(cid)
        if last in statuses:
            return last, round(time.perf_counter() - t0, 1)
        time.sleep(1.0)
    return last, None


# One client for the timed requests: creating an httpx client per request costs
# 100-300 ms on Windows (certificate bundle loading) and would swamp the API's own time.
_TIMED = httpx.Client(headers=DOCTOR, timeout=30)


def timed_get(path):
    t0 = time.perf_counter()
    try:
        r = _TIMED.get(BASE + path)
        code = r.status_code
    except httpx.HTTPError as exc:
        code = type(exc).__name__
    return (time.perf_counter() - t0) * 1000, code


def pct(values, p):
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round(p / 100 * len(s) + 0.5)) - 1))
    return round(s[k], 1)


def summarize(ms):
    return {"n": len(ms), "p50_ms": pct(ms, 50), "p95_ms": pct(ms, 95), "max_ms": round(max(ms), 1) if ms else None,
            "mean_ms": round(statistics.mean(ms), 1) if ms else None}


# ------------------------------------------------------------------ scenarios

def scenario_latency(args):
    stack = Stack(args.mode, args.in_memory, {}, f"{args.label}_latency")
    try:
        stack.start()
        paths = ["/health", "/api/v1/consultations?limit=20"]
        idle = [timed_get(paths[i % 2]) for i in range(50)]
        cid = upload(two_minute_clip())
        # The consultation page polls its status; read it too.
        paths.append(f"/api/v1/consultations/{cid}")
        busy, statuses = [], []
        t0 = time.perf_counter()
        for i in range(50):
            busy.append(timed_get(paths[i % 3]))
            statuses.append(status_of(cid))
            time.sleep(1.0)
        final, waited = wait_status(cid, TERMINAL, 900)
        return {
            "idle": summarize([m for m, _ in idle]),
            "during_processing": summarize([m for m, c in busy]),
            "errors_during_processing": [c for _, c in busy if c != 200],
            "processing_statuses_seen": sorted(set(statuses)),
            "share_of_requests_while_transcribing": round(statuses.count("transcribing") / len(statuses), 2),
            "final_status": final, "seconds_after_burst_to_finish": waited,
            "burst_seconds": round(time.perf_counter() - t0, 1),
        }
    finally:
        stack.stop()


def _run_one(cid_timeout=900):
    t0 = time.perf_counter()
    cid = upload(FIXTURE)
    final, _ = wait_status(cid, TERMINAL, cid_timeout)
    ready_s = round(time.perf_counter() - t0, 1)
    r = get(f"/api/v1/consultations/{cid}")
    record = (r.json().get("medical_record") or {}) if r else {}
    prov = record.get("extraction_provenance") or {}
    out = {"final_status": final, "seconds_to_record": ready_s, "method": prov.get("method"),
           "provider": prov.get("provider"), "model": prov.get("model"),
           "failed_providers": [f"{f.get('provider') or 'all'}: {(f.get('error') or '')[:80]}"
                                for f in prov.get("failed_providers") or []]}
    if final == "pending_doctor_review":
        flags = [f["id"] for f in record.get("unsupported_items") or []]
        flags += [c["id"] for c in record.get("transcript_checks") or [] if c.get("severity") == "warning"]
        httpx.post(f"{BASE}/api/v1/consultations/{cid}/review", headers=DOCTOR, timeout=60,
                   json={"decision": "approved", "confirmed_unsupported_item_ids": flags})
        t1 = time.perf_counter()
        s = httpx.post(f"{BASE}/api/v1/consultations/{cid}/summaries", headers=DOCTOR, json={}, timeout=600)
        out["summary_http"] = s.status_code
        out["seconds_to_summary"] = round(time.perf_counter() - t1, 1)
        body = s.json() if s.headers.get("content-type", "").startswith("application/json") else {}
        out["summary_status"] = body.get("status") or body.get("review_status")
        out["summary_method"] = (body.get("generation_metadata") or body.get("metadata") or {}).get("method")
    return out


def scenario_llm_outage(args):
    hang = HangServer(HANG_PORT)
    url = f"http://127.0.0.1:{HANG_PORT}/v1/chat/completions"
    results = {}
    try:
        for name, env in (("primary_hangs", {"LLM_BASE_URL": url}),
                          ("all_llms_hang", {"LLM_BASE_URL": url, "NVIDIA_BASE_URL": url})):
            stack = Stack(args.mode, args.in_memory, env, f"{args.label}_llm_{name}")
            try:
                stack.start()
                results[name] = [_run_one() for _ in range(args.repeats)]
            finally:
                stack.stop()
        results["hang_server_connections"] = hang.hits
        return results
    finally:
        hang.close()


def _interrupt(args, graceful: bool):
    stack = Stack(args.mode, args.in_memory, {}, f"{args.label}_{'stop' if graceful else 'kill'}")
    try:
        stack.start()
        # Graceful stop: the 30 s clip, which can finish inside the 120 s stop window.
        # Kill: the 2-minute clip, so the job is surely mid-way.
        cid = upload(FIXTURE if graceful else two_minute_clip())
        seen, waited = wait_status(cid, {"transcribing"} | TERMINAL, 300)
        out = {"status_when_interrupted": seen}
        proc = stack.worker_process()
        t0 = time.perf_counter()
        if graceful:
            if os.name == "nt":
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=args.stop_wait)
                out["process_exit_seconds"] = round(time.perf_counter() - t0, 1)
            except subprocess.TimeoutExpired:
                out["process_exit_seconds"] = f">{args.stop_wait} (killed)"
                proc.kill()
                proc.wait(timeout=30)
        else:
            proc.kill()
            proc.wait(timeout=30)
        if args.mode == "split":
            out["status_right_after"] = status_of(cid)
        log_text = (LOGS / f"{stack.tag}_{'worker' if args.mode == 'split' else 'api'}.log").read_text(
            encoding="utf-8", errors="replace")
        out["log_says_job_finished_before_exit"] = "stopped cleanly" in log_text
        out["log_says_job_left_for_lease"] = "unfinished" in log_text
        t_restart = time.perf_counter()
        stack.restart_worker_side()
        final, _ = wait_status(cid, TERMINAL | {"not_found"}, 600)
        out["final_status"] = final
        out["seconds_from_restart_to_final"] = round(time.perf_counter() - t_restart, 1)
        out["seconds_from_interrupt_to_final"] = round(time.perf_counter() - t0, 1)
        r = get(f"/api/v1/consultations/{cid}", ok=(200,))
        if r:
            err = r.json().get("error") or {}
            out["error_code"] = err.get("code")
        out["job_resumed_and_finished"] = final == "pending_doctor_review"
        return out
    finally:
        stack.stop()


def scenario_worker_kill(args):
    return [_interrupt(args, graceful=False) for _ in range(args.repeats)]


def scenario_graceful_stop(args):
    return [_interrupt(args, graceful=True) for _ in range(args.repeats)]


SCENARIOS = {"latency": scenario_latency, "llm_outage": scenario_llm_outage,
             "worker_kill": scenario_worker_kill, "graceful_stop": scenario_graceful_stop}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--mode", choices=["inline", "split"], default="inline")
    ap.add_argument("--in-memory", action="store_true")
    ap.add_argument("--scenarios", default=",".join(SCENARIOS))
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--stop-wait", type=int, default=150, help="seconds to wait for a graceful stop")
    ap.add_argument("--code-root", default=None, help="checkout to run the API/worker from (default: this one)")
    args = ap.parse_args()
    if args.code_root:
        global CODE_ROOT
        CODE_ROOT = Path(args.code_root).resolve()
        # That checkout has no .env of its own: pass this one's settings through the environment.
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    OUT.mkdir(parents=True, exist_ok=True)
    report = {"label": args.label, "mode": args.mode, "in_memory": args.in_memory,
              "code_root": "this checkout" if CODE_ROOT == ROOT else f"other checkout: {CODE_ROOT.name}",
              "started_at": datetime.now(timezone.utc).isoformat(), "audio": "synthetic (fixtures/synthetic)",
              "results": {}}
    for name in [s.strip() for s in args.scenarios.split(",") if s.strip()]:
        print(f"--- {name}", flush=True)
        t0 = time.perf_counter()
        try:
            report["results"][name] = SCENARIOS[name](args)
        except Exception as exc:  # recorded, not raised: one broken scenario must not hide the others
            report["results"][name] = {"error": f"{type(exc).__name__}: {exc}"}
        report["results"][name + "_wall_seconds"] = round(time.perf_counter() - t0, 1)
        print(json.dumps(report["results"][name], indent=1)[:1500], flush=True)
        (OUT / f"{args.label}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    (OUT / f"{args.label}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"-> {OUT / (args.label + '.json')}")


if __name__ == "__main__":
    main()
