"""
Step D: metrics harness.

Runs every available item of eval/dataset.json (plus every labelled line in
tests/expected_transcripts.csv whose audio exists) through the real API
pipeline: upload -> background worker -> audio check -> diarization + ASR ->
transcript check -> LLM extraction -> validation -> persist. Then writes a JSON
report with WER, CER, medication precision/recall, strength accuracy, the
unsupported-medication ("hallucination") rate, and p50/p95 latency per stage
and end to end.

Nothing is mocked. Records are kept in the in-process repositories (no
Supabase writes). Metric definitions are in src/metrics.py and are copied into
the report.

Usage:
    python scripts/step_d_metrics.py [--only ID ...] [--out reports/step_d]
"""

import argparse
import csv
import json
import logging
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ["APP_ENV"] = "production"
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = ""
os.environ["ALLOW_IN_MEMORY_STORAGE"] = "1"  # deliberate: measurement run, no database

from fastapi.testclient import TestClient  # noqa: E402

import src.metrics as M  # noqa: E402
from api.auth import create_test_jwt  # noqa: E402
from api.main import app  # noqa: E402
from step_c_pipeline_run import step_durations  # noqa: E402

TERMINAL = {"pending_doctor_review", "completed", "failed", "needs_review"}


def load_items(manifest_path: Path):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    items, missing = [], []
    for it in manifest["items"]:
        it = dict(it)
        if it.get("gold_transcript_file"):
            lines = (ROOT / it["gold_transcript_file"]).read_text(encoding="utf-8").splitlines()
            it["gold_transcript"] = " ".join(l.split(":", 1)[1].strip() for l in lines if ":" in l)
        if it.get("gold_labels_file"):
            it["gold"] = json.loads((ROOT / it["gold_labels_file"]).read_text(encoding="utf-8"))
        items.append(it)

    with open(ROOT / manifest["labelled_csv"], encoding="utf-8") as f:
        for row in csv.DictReader(f):
            audio = Path(manifest["labelled_csv_audio_dir"]) / row["audio"]
            entry = {"id": f"csv_{Path(row['audio']).stem}", "audio": str(audio).replace("\\", "/"),
                     "language": "ta", "category": row["category"],
                     "gold_transcript": row["expected_text"],
                     "provenance": manifest["labelled_csv_provenance"]}
            (items if (ROOT / audio).exists() else missing).append(entry)

    present = [it for it in items if (ROOT / it["audio"]).exists()]
    missing += [it for it in items if not (ROOT / it["audio"]).exists()]
    return manifest, present, missing


def run_item(client, item, headers, timeout):
    audio = ROOT / item["audio"]

    class CrashWatch(logging.Handler):
        def __init__(self):
            super().__init__()
            self.errors = []

        def emit(self, rec):
            if rec.levelno >= logging.ERROR:
                self.errors.append(rec.getMessage()[:500])

    class FallbackWatch(logging.Handler):
        # src/medical_extractor.py switches to a rule-based fallback when the LLM
        # call fails, and the record does not say so. Catch it from the log.
        def __init__(self):
            super().__init__()
            self.messages = []

        def emit(self, rec):
            if "extraction unavailable" in rec.getMessage():
                self.messages.append(rec.getMessage()[:300])

    watch = CrashWatch()
    fb = FallbackWatch()
    logging.getLogger("postvisit.worker").addHandler(watch)
    logging.getLogger("src.medical_extractor").addHandler(fb)
    try:
        t0 = time.perf_counter()
        with open(audio, "rb") as f:
            r = client.post("/api/v1/consultations/process", headers=headers,
                            files={"file": (audio.name, f, "application/octet-stream")},
                            data={"language": item["language"]})
        upload_s = round(time.perf_counter() - t0, 3)
        body = r.json()
        cid = body.get("consultation_id")
        if r.status_code != 200 or not cid:
            return {"error": f"upload failed: HTTP {r.status_code} {body}", "upload_seconds": upload_s}

        status = None
        while time.perf_counter() - t0 < timeout and not watch.errors:
            status = client.get(f"/api/v1/consultations/{cid}", headers=headers).json().get("status")
            if status in TERMINAL:
                break
            time.sleep(2)
        e2e = round(time.perf_counter() - t0, 3)
        cons = client.get(f"/api/v1/consultations/{cid}", headers=headers).json()
        hist = client.get(f"/api/v1/consultations/{cid}/workflow", headers=headers).json()
    finally:
        logging.getLogger("postvisit.worker").removeHandler(watch)
        logging.getLogger("src.medical_extractor").removeHandler(fb)

    turns = cons.get("transcript") or []
    record = cons.get("medical_record") or {}
    prov = record.get("extraction_provenance") or {}
    # The record now says how it was extracted; the log watch stays as a
    # cross-check for records written before provenance existed.
    if prov.get("method"):
        path = "llm" if prov["method"] == "llm" else "rule-based fallback"
    else:
        path = "rule-based fallback" if fb.messages else "llm"
    return {
        "consultation_id": cid,
        "final_status": status,
        "worker_errors": watch.errors,
        "extraction_path": path,
        "extraction_provenance": prov,
        "fallback_reason": fb.messages[:1] or prov.get("failed_providers") or [],
        "error": cons.get("error"),
        "audio_duration_sec": (cons.get("input") or {}).get("duration_seconds"),
        "upload_seconds": upload_s,
        "end_to_end_seconds": e2e,
        "steps": step_durations(hist),
        "transcript": " ".join(t.get("text", "") for t in turns),
        "medications": record.get("medications") or [],
        "unsupported_items_flagged_by_app": record.get("unsupported_items") or [],
    }


def score(item, res):
    s = {}
    hyp = res.get("transcript") or ""
    if item.get("gold_transcript"):
        s["wer"] = M.wer(item["gold_transcript"], hyp)
        s["cer"] = M.cer(item["gold_transcript"], hyp)
    if item.get("gold", {}).get("medications") is not None:
        s["medications"] = M.medication_scores(res.get("medications"), item["gold"]["medications"])
    unsupported = M.unsupported_medications(res.get("medications"), hyp)
    s["extracted_medication_count"] = len(res.get("medications") or [])
    s["unsupported_medications"] = unsupported
    s["unsupported_medication_count"] = len(unsupported)
    return s


def mean(vals):
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def aggregate(results):
    agg = {}
    for lang in sorted({r["language"] for r in results}):
        rs = [r for r in results if r["language"] == lang and r["run"].get("final_status") == "pending_doctor_review"]
        with_gold = [r for r in rs if r["scores"].get("wer") is not None]
        llm_rs = [r for r in rs if r["run"].get("extraction_path") == "llm"]
        med = [r["scores"]["medications"] for r in llm_rs if "medications" in r["scores"]]
        tp = sum(m["true_positives"] for m in med)
        n_pred = sum(m["predicted"] for m in med)
        n_gold = sum(m["gold"] for m in med)
        st_ok = sum(m["strength_correct"] for m in med)
        st_n = sum(m["strength_total"] for m in med)
        n_extracted = sum(r["scores"]["extracted_medication_count"] for r in llm_rs)
        n_unsupported = sum(r["scores"]["unsupported_medication_count"] for r in llm_rs)
        agg[lang] = {
            "items_completed": len(rs),
            "items_with_gold_transcript": len(with_gold),
            "wer_mean": mean([r["scores"]["wer"] for r in with_gold]),
            "cer_mean": mean([r["scores"]["cer"] for r in with_gold]),
            "items_extracted_by_llm": len(llm_rs),
            "items_extracted_by_fallback": len(rs) - len(llm_rs),
            "items_with_gold_medications": len(med),
            "medication_precision_micro": round(tp / n_pred, 4) if n_pred else None,
            "medication_recall_micro": round(tp / n_gold, 4) if n_gold else None,
            "strength_accuracy_micro": round(st_ok / st_n, 4) if st_n else None,
            "extracted_medications": n_extracted,
            "unsupported_medications": n_unsupported,
            "unsupported_medications_per_consultation": round(n_unsupported / len(llm_rs), 4) if llm_rs else None,
        }
    return agg


def latency(results):
    done = [r for r in results if r["run"].get("final_status") == "pending_doctor_review"]
    out = {"n": len(done), "end_to_end": {}, "per_stage": {}, "real_time_factor": {}}
    e2e = [r["run"]["end_to_end_seconds"] for r in done]
    out["end_to_end"] = {"p50": M.percentile(e2e, 50), "p95": M.percentile(e2e, 95), "max": max(e2e) if e2e else None}
    rtf = [r["run"]["end_to_end_seconds"] / r["run"]["audio_duration_sec"]
           for r in done if r["run"].get("audio_duration_sec")]
    out["real_time_factor"] = {"p50": M.percentile(rtf, 50), "p95": M.percentile(rtf, 95)}
    up = [r["run"]["upload_seconds"] for r in done]
    out["per_stage"]["UPLOAD_HTTP"] = {"p50": M.percentile(up, 50), "p95": M.percentile(up, 95)}
    names = []
    for r in done:
        for s in r["run"]["steps"]:
            if s["step"] not in names:
                names.append(s["step"])
    for n in names:
        vals = [s["seconds"] for r in done for s in r["run"]["steps"] if s["step"] == n]
        out["per_stage"][n] = {"p50": M.percentile(vals, 50), "p95": M.percentile(vals, 95)}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", default="eval/dataset.json")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--out", default="reports/step_d")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--llm-wait", type=int, default=600,
                    help="Seconds to wait before re-running an item whose LLM call got HTTP 429")
    ap.add_argument("--max-llm-waits", type=int, default=18,
                    help="Re-runs per item after HTTP 429 (0 = accept the fallback)")
    args = ap.parse_args()

    manifest, items, missing = load_items(ROOT / args.manifest)
    if args.only:
        items = [i for i in items if i["id"] in args.only]

    headers = {"Authorization": "Bearer " + create_test_jwt(
        role="doctor", user_id="DR-SYN-EVAL", email="dr.eval@postvisit.invalid")}

    from src.asr import get_model
    t0 = time.perf_counter()
    get_model()  # warm the ASR models so load time is not charged to the first item
    if any(i["language"] == "en" for i in items):
        from src.asr_english import get_whisper_model
        get_whisper_model()
    model_load_s = round(time.perf_counter() - t0, 2)

    out_dir = ROOT / args.out
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    results = []

    def write_report(complete):
        report = build_report(results, items, missing, manifest, model_load_s, complete)
        for p in (out_dir / f"metrics_{stamp}.json", out_dir / "latest.json"):
            p.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return report

    with TestClient(app) as client:
        for it in items:
            print(f"[{len(results) + 1}/{len(items)}] {it['id']} ...", flush=True)
            run = run_item(client, it, headers, args.timeout)
            rate_limited_runs = 0
            # The LLM provider caps requests per day. A 429 makes the extractor fall
            # back silently; re-run the whole item later rather than score the fallback.
            while (run.get("extraction_path") != "llm" and rate_limited_runs < args.max_llm_waits
                   and any("429" in str(m) for m in run.get("fallback_reason", []))):
                rate_limited_runs += 1
                print(f"    LLM rate-limited (HTTP 429); waiting {args.llm_wait}s, retry {rate_limited_runs}", flush=True)
                time.sleep(args.llm_wait)
                run = run_item(client, it, headers, args.timeout)
            run["rate_limited_reruns"] = rate_limited_runs
            sc = score(it, run) if run.get("final_status") == "pending_doctor_review" else {}
            results.append({"id": it["id"], "language": it["language"], "audio": it["audio"],
                            "category": it.get("category"), "provenance": it["provenance"],
                            "gold_transcript": it.get("gold_transcript"), "run": run, "scores": sc})
            print(f"    status={run.get('final_status')} extraction={run.get('extraction_path')} "
                  f"e2e={run.get('end_to_end_seconds')}s "
                  f"wer={sc.get('wer')} cer={sc.get('cer')}", flush=True)
            write_report(complete=False)  # a stopped run keeps every item scored so far

    report = write_report(complete=True)
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("accuracy_by_language", "latency_seconds", "failures")},
                     ensure_ascii=False, indent=2))
    print(f"Report: {out_dir / 'latest.json'}")


def build_report(results, items, missing, manifest, model_load_s, complete):
    from src.asr import DEFAULT_MODEL_ID
    return {
        "complete": complete,
        "items_done": len(results),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "git_commit": os.popen("git rev-parse --short HEAD").read().strip(),
        "hardware": {"processor": platform.processor(), "machine": platform.machine(),
                     "os": platform.platform(), "cpu_count": os.cpu_count(), "device": "cpu"},
        "asr_model": {"ta": DEFAULT_MODEL_ID,
                      "en": "faster-whisper " + os.getenv("WHISPER_MODEL", "large-v3-turbo")},
        "llm_model": os.getenv("LLM_MODEL"),
        "llm_provider": os.getenv("LLM_PROVIDER"),
        "llm_fallback": ("nvidia " + os.getenv("NVIDIA_MODEL", "meta/llama-3.3-70b-instruct"))
                        if os.getenv("NVIDIA_API_KEY") else None,
        "storage": "in-memory (no Supabase writes)",
        "asr_model_warm_load_seconds": model_load_s,
        "metric_definitions": M.__doc__.strip(),
        "dataset": {"items_run": len(items), "items_missing_audio": [m["id"] for m in missing],
                    "excluded": manifest.get("excluded", [])},
        "failures": [{"id": r["id"], "status": r["run"].get("final_status"),
                      "error": r["run"].get("error"), "worker_errors": r["run"].get("worker_errors")}
                     for r in results if r["run"].get("final_status") != "pending_doctor_review"],
        "accuracy_by_language": aggregate(results),
        "latency_seconds": latency(results),
        "items": results,
    }


if __name__ == "__main__":
    main()
