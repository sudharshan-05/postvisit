"""
Latency measurements for docs/latency.md: how long the doctor waits for a record.

Runs the real API (uvicorn, inline worker, records in memory) as a separate process,
like scripts/reliability/fault_tests.py, so the numbers include everything a real
upload goes through (decode, checks, speech recognition, LLM extraction).

Scenarios
  asr     speech recognition alone, in this process: the old Whisper settings (beam 5,
          one window at a time, all CPU threads) against the new defaults, on the same
          clip, with the word error rate against the script.
  upload  upload the 2-minute clip and time it until the record waits for review.
  live    send the same clip as a live recording, in 5-second pieces at the speed it
          was "spoken" (real time), then press stop: time from stop to record ready.
          Needs the new code.

Usage
  python scripts/latency/measure_latency.py --label after --scenarios asr,upload,live
  python scripts/latency/measure_latency.py --label before --scenarios upload --code-root <old checkout>

Writes reports/latency/<label>.json. Audio is the synthetic clip (fixtures/synthetic)
repeated to 125 s; ffmpeg makes the browser-like webm/opus copy for the live run.
"""

import argparse
import json
import math
import os
import platform
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "reports" / "latency"
LOGS = OUT / "logs"
PY = sys.executable
PORT = 8766
BASE = f"http://127.0.0.1:{PORT}"
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_latency", "X-Doctor-Name": "Dr. Latency"}
READY = {"pending_doctor_review", "needs_review", "completed"}
TERMINAL = READY | {"failed"}
FIXTURE = ROOT / "fixtures" / "synthetic" / "english_consult_01.wav"
SCRIPT = ROOT / "fixtures" / "synthetic" / "english_consult_01.txt"
CODE_ROOT = ROOT


def clip_wav() -> Path:
    """The synthetic consultation repeated to at least 120 s (same clip as the fault tests)."""
    sys.path.insert(0, str(ROOT / "scripts" / "reliability"))
    import fault_tests  # noqa: E402
    return fault_tests.two_minute_clip()


def clip_webm() -> Path:
    """The clip as a browser would record it: webm/opus, 48 kHz."""
    target = OUT / "audio_2min.webm"
    if not target.exists():
        OUT.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(clip_wav()), "-c:a", "libopus",
                        "-b:a", "32k", "-ar", "48000", str(target)], check=True)
    return target


def gold_text(repeats: int) -> str:
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    one = " ".join(re.sub(r"^[A-Z]+:\s*", "", line) for line in lines if line.strip())
    return " ".join([one] * repeats)


def clip_repeats() -> int:
    import wave
    with wave.open(str(FIXTURE), "rb") as a, wave.open(str(clip_wav()), "rb") as b:
        return round(b.getnframes() / a.getnframes())


def hardware() -> dict:
    info = {"os": platform.platform(), "python": platform.python_version(), "logical_cpus": os.cpu_count()}
    if os.name == "nt":
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "$c=Get-CimInstance Win32_Processor; $m=(Get-CimInstance Win32_ComputerSystem)."
                                  "TotalPhysicalMemory; \"$($c.Name)|$($c.NumberOfCores)|$([math]::Round($m/1GB,1))\""],
                                 capture_output=True, text=True, timeout=30).stdout.strip()
            name, cores, ram = out.split("|")
            info.update(cpu=name.strip(), physical_cores=int(cores), ram_gb=float(ram))
        except Exception as exc:
            info["cpu_error"] = str(exc)
    info["gpu"] = "none used (CPU only)"
    return info


# ------------------------------------------------------------------ API process

class Api:
    def __init__(self, tag: str, env: dict):
        self.env = dict(os.environ)
        self.env.update({"APP_ENV": "test", "PYTHONIOENCODING": "utf-8", "WORKER_MODE": "inline",
                         "SUPABASE_URL": "", "SUPABASE_SERVICE_ROLE_KEY": "",
                         "UPLOAD_DIR": str(OUT / "uploads"), "UPLOADS_PER_MINUTE": "1000"})
        self.env.update(env)
        self.tag = tag
        self.proc = None

    def start(self):
        LOGS.mkdir(parents=True, exist_ok=True)
        (OUT / "uploads").mkdir(parents=True, exist_ok=True)
        log = open(LOGS / f"{self.tag}_api.log", "ab")
        self.proc = subprocess.Popen([PY, "-m", "uvicorn", "api.main:app", "--host", "127.0.0.1", "--port", str(PORT),
                                      "--log-level", "warning"], cwd=str(CODE_ROOT), env=self.env,
                                     stdout=log, stderr=subprocess.STDOUT)
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 180:
            try:
                if httpx.get(BASE + "/ready", timeout=5).status_code in (200, 503):
                    return round(time.perf_counter() - t0, 1)
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        raise TimeoutError("API did not start")

    def wait_models(self, seconds=600):
        """Seconds until the worker reports every preloaded model loaded (new code only)."""
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < seconds:
            try:
                models = (httpx.get(BASE + "/health", timeout=10).json().get("worker") or {}).get("models") or {}
                if models and all(m.get("state") in ("loaded", "failed") for m in models.values()):
                    return round(time.perf_counter() - t0, 1), models
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(1.0)
        raise TimeoutError("models not loaded")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=30)


def wait_ready(client: httpx.Client, cid: str, seconds=1800):
    t0 = time.perf_counter()
    status = None
    while time.perf_counter() - t0 < seconds:
        r = client.get(f"/api/v1/consultations/{cid}")
        status = r.json().get("status") if r.status_code == 200 else None
        if status in TERMINAL:
            return status, time.perf_counter() - t0
        time.sleep(0.5)
    return status, None


def transcript_wer(client: httpx.Client, cid: str) -> float:
    from src import metrics as M
    body = client.get(f"/api/v1/consultations/{cid}").json()
    turns = body.get("transcript") or []
    text = " ".join(t.get("text", "") for t in turns) if isinstance(turns, list) else str(turns)
    return round(M.wer(gold_text(clip_repeats()), text), 4)


def transcription_info(client: httpx.Client, cid: str) -> dict:
    r = client.get(f"/api/v1/consultations/{cid}/progress")
    if r.status_code != 200:
        return {}
    step = next((s for s in r.json().get("steps", []) if s.get("step_id") == "transcription"), {})
    return step.get("details") or {}


# ------------------------------------------------------------------ scenarios

def scenario_asr(args) -> dict:
    """The speech step alone: old settings against the new defaults, same clip, same process."""
    import numpy as np  # noqa: F401
    from faster_whisper import BatchedInferencePipeline, WhisperModel
    from src import metrics as M
    from src.asr_english import SCENE_PROMPT, cpu_threads
    from src.audio_processor import load_and_normalize_audio

    wav, sr = load_and_normalize_audio(str(clip_wav()))
    samples = wav.squeeze(0).numpy()
    seconds = len(samples) / sr
    gold = gold_text(clip_repeats())
    out = {"clip_seconds": round(seconds, 1)}
    configs = {
        "before (beam 5, one window at a time, all threads)": dict(threads=os.cpu_count() or 4, beam=5, batch=0),
        f"after (greedy, batched 8, {cpu_threads()} threads)": dict(threads=cpu_threads(), beam=1, batch=8),
    }
    for name, c in configs.items():
        t0 = time.perf_counter()
        model = WhisperModel("large-v3-turbo", device="cpu", compute_type="int8", cpu_threads=c["threads"])
        load = time.perf_counter() - t0
        list(model.transcribe(samples[:sr], language="en", beam_size=1)[0])  # first-call set-up
        common = dict(language="en", beam_size=c["beam"], initial_prompt=SCENE_PROMPT,
                      condition_on_previous_text=False, word_timestamps=True)
        t0 = time.perf_counter()
        if c["batch"]:
            segs, _ = BatchedInferencePipeline(model).transcribe(samples, batch_size=c["batch"], **common)
        else:
            segs, _ = model.transcribe(samples, vad_filter=False, **common)
        text = " ".join(s.text.strip() for s in segs)
        took = time.perf_counter() - t0
        out[name] = {"model_load_seconds": round(load, 1), "transcribe_seconds": round(took, 1),
                     "seconds_per_audio_second": round(took / seconds, 3), "wer": round(M.wer(gold, text), 4)}
        print(name, out[name], flush=True)
        del model
    return out


def scenario_upload(args) -> dict:
    api = Api(f"{args.label}_upload", {"PRELOAD_MODELS": args.preload} if args.preload else {})
    res = {"api_start_seconds": api.start()}
    try:
        if args.wait_models:
            res["model_warmup_seconds"], res["models"] = api.wait_models()
        with httpx.Client(base_url=BASE, headers=DOCTOR, timeout=120) as client:
            t0 = time.perf_counter()
            with open(clip_wav(), "rb") as fh:
                r = client.post("/api/v1/consultations/process", files={"file": ("clip.wav", fh, "audio/wav")},
                                data={"language": "en", "patient_id": "PT-LATENCY"})
            r.raise_for_status()
            cid = r.json()["consultation_id"]
            status, waited = wait_ready(client, cid)
            res.update(status=status, upload_to_ready_seconds=round(time.perf_counter() - t0, 1) if waited else None,
                       wer=transcript_wer(client, cid), transcription=transcription_info(client, cid))
    finally:
        api.stop()
    return res


def scenario_live(args) -> dict:
    api = Api(f"{args.label}_live", {"PRELOAD_MODELS": args.preload or "en,ta"})
    res = {"api_start_seconds": api.start()}
    try:
        res["model_warmup_seconds"], res["models"] = api.wait_models()
        data = clip_webm().read_bytes()
        audio_seconds = clip_repeats() * 62.48
        pieces = math.ceil(audio_seconds / 5.0)
        size = math.ceil(len(data) / pieces)
        lag = []
        with httpx.Client(base_url=BASE, headers=DOCTOR, timeout=120) as client:
            r = client.post("/api/v1/consultations/live", data={"language": "en", "extension": ".webm",
                                                                "patient_id": "PT-LATENCY"})
            r.raise_for_status()
            sid = r.json()["session_id"]
            start = time.perf_counter()
            for i in range(pieces):
                # Each piece leaves when its 5 seconds have been "spoken".
                time.sleep(max(0.0, start + (i + 1) * 5.0 - time.perf_counter()))
                client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": i},
                            content=data[i * size:(i + 1) * size]).raise_for_status()
                if i % 3 == 2:
                    s = client.get(f"/api/v1/consultations/live/{sid}").json()
                    lag.append({"spoken": round(min((i + 1) * 5.0, audio_seconds), 1),
                                "transcribed": s["transcribed_seconds"]})
            s = client.get(f"/api/v1/consultations/live/{sid}").json()
            res["transcribed_when_stopped_seconds"] = s["transcribed_seconds"]
            stop = time.perf_counter()
            r = client.post(f"/api/v1/consultations/live/{sid}/finish", json={"last_seq": pieces - 1})
            r.raise_for_status()
            cid = r.json()["consultation_id"]
            status, _ = wait_ready(client, cid)
            res.update(status=status, audio_seconds=round(audio_seconds, 1), pieces=pieces,
                       stop_to_ready_seconds=round(time.perf_counter() - stop, 1),
                       wer=transcript_wer(client, cid), transcription=transcription_info(client, cid),
                       transcript_during_recording=lag)
    finally:
        api.stop()
    return res


SCENARIOS = {"asr": scenario_asr, "upload": scenario_upload, "live": scenario_live}


def main():
    global CODE_ROOT
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--scenarios", default="asr,upload,live")
    ap.add_argument("--code-root", default=None, help="checkout to run the API from (default: this one)")
    ap.add_argument("--preload", default=None, help="PRELOAD_MODELS for the API (new code), e.g. en,ta")
    ap.add_argument("--wait-models", action="store_true", help="upload only after the models are loaded")
    args = ap.parse_args()
    if args.code_root:
        CODE_ROOT = Path(args.code_root).resolve()
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")  # that checkout has no .env of its own
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{args.label}.json"
    report = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"label": args.label, "results": {}}
    report.update(code_root="this checkout" if CODE_ROOT == ROOT else f"other checkout: {CODE_ROOT.name}",
                  hardware=hardware(), audio="synthetic (fixtures/synthetic), 125 s English")
    for name in [s.strip() for s in args.scenarios.split(",") if s.strip()]:
        print(f"--- {name}", flush=True)
        try:
            report["results"][name] = SCENARIOS[name](args)
        except Exception as exc:  # recorded: one broken scenario must not hide the others
            report["results"][name] = {"error": f"{type(exc).__name__}: {exc}"}
        report["results"][name]["measured_at"] = datetime.now(timezone.utc).isoformat()
        print(json.dumps(report["results"][name], indent=1)[:2000], flush=True)
        path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"-> {path}")


if __name__ == "__main__":
    main()
