"""
Step C: one real end-to-end run of the PostVisit API on a single recording.

upload -> (worker) audio/ASR/diarization/extraction -> doctor sign-off
       -> patient summary -> summary approval -> patient view

Nothing is mocked. The FastAPI app runs in-process (Starlette TestClient, with
its lifespan, so the real background worker runs). ASR is the local
IndicConformer model, extraction and summary use the LLM in .env, and records
go to whatever Supabase project .env points at.

APP_ENV is forced to "production" so real JWT verification is used. Tokens are
minted locally and signed with SUPABASE_JWT_SECRET for two synthetic identities.

Usage:
    python scripts/step_c_pipeline_run.py <audio> --label ta_synthetic_01 \
        --patient-id PT-SYN-TA-01 [--language ta]

Writes reports/step_c/<label>.json. Every failed call is recorded, not raised.
"""

import argparse
import re
import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["APP_ENV"] = "production"  # before any api import; load_dotenv does not override
IN_MEMORY = "--in-memory" in sys.argv
if IN_MEMORY:
    # Same mechanism as tests/conftest.py: blank values win over .env, so the
    # repositories use their in-memory fallback. ASR and LLM stay real.
    os.environ["SUPABASE_URL"] = ""
    os.environ["SUPABASE_SERVICE_ROLE_KEY"] = ""
    os.environ["ALLOW_IN_MEMORY_STORAGE"] = "1"  # deliberate: measurement run, no database

from fastapi.testclient import TestClient  # noqa: E402

from api.auth import create_test_jwt  # noqa: E402  (signs with SUPABASE_JWT_SECRET when set)
from api.main import app  # noqa: E402

TERMINAL = {"pending_doctor_review", "completed", "failed", "needs_review"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_ts(s):
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Run:
    def __init__(self, client: TestClient):
        self.client = client
        self.calls = []
        self.failures = []

    def call(self, name, method, url, expect=(200,), **kw):
        t0 = time.perf_counter()
        r = self.client.request(method, url, **kw)
        dt = round(time.perf_counter() - t0, 3)
        try:
            body = r.json()
        except ValueError:
            body = r.text[:2000]
        entry = {"name": name, "method": method, "url": url, "status": r.status_code, "seconds": dt}
        self.calls.append(entry)
        if r.status_code not in expect:
            self.failures.append({"stage": name, "status": r.status_code, "body": body})
        return r.status_code, body, dt


def step_durations(history):
    out = []
    for s in (history or {}).get("steps", []):
        # Older runs (before steps were marked "running") have no started_at;
        # steps are created when they start, so created_at is the start time.
        a = parse_ts(s.get("started_at") or s.get("created_at"))
        b = parse_ts(s.get("completed_at"))
        out.append({
            "step": s.get("step_name"),
            "status": s.get("status"),
            "attempt": s.get("attempt"),
            "seconds": round((b - a).total_seconds(), 3) if a and b else None,
            "error": s.get("error"),
        })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--label", required=True)
    ap.add_argument("--patient-id", required=True)
    ap.add_argument("--language", default="ta", choices=["ta", "en"], help="Spoken language of the consultation")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--in-memory", action="store_true",
                    help="Do not use Supabase; keep records in the in-process repositories")
    ap.add_argument("--doctor-rename", action="append", default=[], metavar="HEARD=NAME",
                    help="At sign-off, type NAME for a flagged medicine heard as HEARD (as the doctor does "
                         "in the panel's name box); HEARD is the name, or 'unnamed-N' for a dose with no name")
    ap.add_argument("--doctor-edit", action="append", default=[], metavar="NAME.FIELD=VALUE",
                    help="When a flag asks about FIELD (strength, frequency, timing, duration) of medicine NAME, "
                         "correct it to VALUE (empty = 'not said'), as the doctor does in the panel; "
                         "e.g. 'amlodipine.strength=5 mg'")
    ap.add_argument("--out-dir", default=str(ROOT / "reports" / "step_c"),
                    help="Where the report goes (reports/private for the owner's own recordings)")
    args = ap.parse_args()
    renames = {}
    for item in args.doctor_rename:
        heard, _, name = item.partition("=")
        if not heard.strip() or not name.strip():
            sys.exit(f"--doctor-rename needs HEARD=NAME, got {item!r}")
        renames[re.sub(r"[^a-z0-9]+", "-", heard.lower()).strip("-")] = name.strip()

    edits = {}
    for item in args.doctor_edit:
        target, _, val = item.partition("=")
        med, _, field = target.partition(".")
        if not med.strip() or field not in ("strength", "frequency", "timing", "duration"):
            sys.exit(f"--doctor-edit needs NAME.FIELD=VALUE with FIELD strength/frequency/timing/duration, got {item!r}")
        edits[(re.sub(r"[^a-z0-9]+", "-", med.lower()).strip("-"), field)] = val.strip() or None

    audio = Path(args.audio)
    if not os.getenv("SUPABASE_JWT_SECRET"):
        sys.exit("SUPABASE_JWT_SECRET is not set; production auth would reject every call.")

    doctor_tok = create_test_jwt(role="doctor", user_id="DR-SYN-01", email="dr.synthetic@postvisit.invalid")
    patient_tok = create_test_jwt(role="patient", user_id=args.patient_id, email="pt.synthetic@postvisit.invalid")
    H_DR = {"Authorization": f"Bearer {doctor_tok}"}
    H_PT = {"Authorization": f"Bearer {patient_tok}"}

    report = {
        "label": args.label,
        "audio_file": audio.name,
        "data_provenance": "synthetic or consented (stated by repo owner); not real patient data",
        "started_at": now(),
        "app_env": os.environ["APP_ENV"],
        "storage_mode": "in-memory" if IN_MEMORY else "supabase (.env)",
        "supabase_connected": None,
        "llm_model": os.getenv("LLM_MODEL"),
        "hardware": {"machine": platform.machine(), "processor": platform.processor(),
                     "os": platform.platform(), "torch_device": "cpu"},
        "stages": {},
        "auth_probe": {},
    }

    with TestClient(app) as client:
        run = Run(client)
        from api.repositories.consultation_repository import get_consultation_repository
        report["supabase_connected"] = bool(get_consultation_repository().is_connected)

        # --- Auth probe: does the consultations API accept calls with no token? ---
        sc, _, _ = run.call("probe_list_no_token", "GET", "/api/v1/consultations", expect=(200, 401, 403))
        sc2, _, _ = run.call("probe_patient_no_token", "GET", "/api/v1/patient/overview", expect=(200, 401, 403))
        report["auth_probe"] = {"GET /api/v1/consultations without token": sc,
                                "GET /api/v1/patient/overview without token": sc2}

        # --- 1. Upload ---
        t_start = time.perf_counter()
        with open(audio, "rb") as f:
            sc, body, dt = run.call("upload", "POST", "/api/v1/consultations/process", headers=H_DR,
                                    files={"file": (audio.name, f, "audio/wav")},
                                    data={"language": args.language, "patient_id": args.patient_id})
        report["stages"]["upload"] = {"http_status": sc, "seconds": dt, "response": body}
        cid = body.get("consultation_id") if isinstance(body, dict) else None
        report["consultation_id"] = cid
        if not cid:
            return finish(report, run, t_start, args.label, args.out_dir)

        # --- 2. Wait for the worker ---
        # The worker logs an unhandled exception but never marks the consultation
        # failed (src/workflow/worker.py _job_wrapper), so watch its log too.
        import logging

        class _CrashWatch(logging.Handler):
            errors = []

            def emit(self, rec):
                if rec.levelno >= logging.ERROR and cid in rec.getMessage():
                    self.errors.append(rec.getMessage()[:1000])

        watch = _CrashWatch()
        logging.getLogger("postvisit.worker").addHandler(watch)
        t0 = time.perf_counter()
        status = None
        while time.perf_counter() - t0 < args.timeout and not watch.errors:
            r = client.get(f"/api/v1/consultations/{cid}", headers=H_DR)
            status = r.json().get("status") if r.status_code == 200 else f"http_{r.status_code}"
            if status in TERMINAL:
                break
            time.sleep(3)
        wait_s = round(time.perf_counter() - t0, 2)
        _, cons, _ = run.call("get_consultation", "GET", f"/api/v1/consultations/{cid}", headers=H_DR)
        _, hist, _ = run.call("get_workflow", "GET", f"/api/v1/consultations/{cid}/workflow", headers=H_DR)
        report["stages"]["worker"] = {"final_status": status, "wall_seconds": wait_s,
                                      "steps": step_durations(hist), "worker_crash": watch.errors}
        if isinstance(cons, dict):
            report["stages"]["worker"]["transcript"] = cons.get("transcript")
            report["stages"]["worker"]["medical_record"] = cons.get("medical_record")
            report["stages"]["worker"]["validation"] = cons.get("validation")
            report["stages"]["worker"]["error"] = cons.get("error")
            report["stages"]["worker"]["input"] = cons.get("input")
        if status != "pending_doctor_review":
            run.failures.append({"stage": "worker", "status": status,
                                 "body": "workflow did not reach pending_doctor_review"})
            return finish(report, run, t_start, args.label, args.out_dir)

        # --- 3. Doctor sign-off ---
        # Does what a doctor does in the sign-off panel (RecordSignOff.tsx): for a
        # misheard name, type the name given with --doctor-rename, or else pick the
        # suggested medicine; for a flag about a field named in --doctor-edit, correct
        # the field; acknowledge transcript warnings; confirm every other flag. The
        # server re-checks what is sent and may answer 409 with new flags (e.g. the
        # usual-dose check on a renamed medicine); those get the same treatment.
        # Automated here for the test run; every decision is written to the report.
        record = (report["stages"]["worker"].get("medical_record") or {})
        record = dict(record) if isinstance(record, dict) else {}
        meds = [dict(m) for m in record.get("medications") or []]
        original = [dict(m) for m in meds]
        confirmed, decisions, drop = [], [], set()
        field_of = {"strength": "strength", "dose_range": "strength", "duration": "duration",
                    "frequency": "frequency", "timing": "timing"}
        key_of = lambda name: re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")

        def decide(flags):
            for f in flags:
                idx = f.get("medication_index")
                ok_idx = idx is not None and idx < len(meds)
                typed = renames.get(f["id"].split(":")[0]) if f.get("check") == "spelling" else None
                field = field_of.get(f.get("check"))
                edit_key = (key_of(meds[idx].get("name")), field) if ok_idx and field else None
                if f.get("check") == "spelling" and not f.get("medication_name") and not typed and ok_idx:
                    # A dose with no name cannot be confirmed; with no name to type, the doctor removes it.
                    decisions.append({"flag": f["id"], "action": "removed (no name given)",
                                      "was": meds[idx].get("source_text")})
                    drop.add(idx)
                elif typed and ok_idx:
                    decisions.append({"flag": f["id"], "action": f"typed name {typed}", "was": meds[idx].get("name")})
                    meds[idx]["name"] = typed
                    confirmed.append(key_of(typed) + ":name")
                elif f.get("check") == "spelling" and f.get("suggestions") and ok_idx:
                    new = f["suggestions"][0]
                    decisions.append({"flag": f["id"], "action": f"use suggestion {new}", "was": meds[idx].get("name")})
                    meds[idx]["name"] = new
                    confirmed.append(key_of(new) + ":name")
                elif edit_key in edits:
                    new = edits[edit_key]
                    decisions.append({"flag": f["id"], "action": f"corrected {field} to {new!r}",
                                      "was": meds[idx].get(field)})
                    meds[idx][field] = new
                    if field in ("strength", "duration"):
                        confirmed.append(f"{key_of(meds[idx].get('name'))}:{field}")
                else:
                    decisions.append({"flag": f["id"], "action": "confirmed as correct"})
                    confirmed.append(f["id"])

        def body_now():
            sent = []
            for i, m in enumerate(meds):
                if i in drop:
                    continue
                changed = {k: {"from": original[i].get(k), "to": m.get(k)}
                           for k in ("name", "strength", "frequency", "timing", "duration")
                           if (original[i].get(k) or None) != (m.get(k) or None)}
                sent.append({**m, "doctor_edits": changed} if changed else m)
            return {"decision": "amended" if decisions else "approved",
                    "notes": "Step C test run (automated sign-off).",
                    "corrected_medical_record": {**record, "medications": sent},
                    "confirmed_unsupported_item_ids": confirmed}

        decide(record.get("unsupported_items") or [])
        for c in record.get("transcript_checks") or []:
            if c.get("severity") == "warning":
                decisions.append({"flag": c["id"], "action": "acknowledged transcript warning", "was": c["message"]})
                confirmed.append(c["id"])
        sc, body, dt = run.call("doctor_signoff", "POST", f"/api/v1/consultations/{cid}/review", headers=H_DR,
                                expect=(200, 409), json=body_now())
        first_response = body
        for attempt in (1, 2):
            if sc != 409 or not isinstance(body, dict):
                break
            err = body.get("error") or {}
            decide(err.get("unsupported_items") or [])
            for c in err.get("transcript_checks") or []:
                decisions.append({"flag": c["id"], "action": "acknowledged after 409"})
                confirmed.append(c["id"])
            sc, body, dt = run.call(f"doctor_signoff_retry{attempt}", "POST", f"/api/v1/consultations/{cid}/review",
                                    headers=H_DR, expect=(200, 409), json=body_now())
        if sc == 409:
            run.failures.append({"stage": "doctor_signoff", "status": 409, "body": body})
        report["stages"]["doctor_signoff"] = {"http_status": sc, "seconds": dt, "response": body,
                                              "first_response": first_response, "flag_decisions": decisions,
                                              "transcript_checks": record.get("transcript_checks") or []}

        # --- 4. Patient summary (LLM). The API refuses this until the record is doctor-approved. ---
        sc, summ, dt = run.call("generate_summary", "POST", f"/api/v1/consultations/{cid}/summaries",
                                headers=H_DR, json={})  # defaults to the consultation's language
        report["stages"]["summary"] = {"http_status": sc, "seconds": dt, "response": summ}
        summary_id = None
        if isinstance(summ, dict):
            summary_id = summ.get("summary_id") or summ.get("id")

        # --- 5. Summary approval ---
        if summary_id:
            sc, body, dt = run.call("summary_approve", "POST", f"/api/v1/summaries/{summary_id}/review",
                                    headers=H_DR, json={"doctor_name": "Dr. Synthetic (Step C)",
                                                        "decision": "approved", "notes": "Step C test run."})
            report["stages"]["summary_approval"] = {"http_status": sc, "seconds": dt, "response": body}
        else:
            run.failures.append({"stage": "summary_approval", "status": None, "body": "no summary_id returned"})

        # --- 6. Patient view ---
        sc, body, dt = run.call("patient_last_visit", "GET", "/api/v1/patient/last-visit",
                                headers=H_PT, params={"consultation_id": cid})
        report["stages"]["patient_view"] = {"http_status": sc, "seconds": dt, "response": body}
        sc, body, dt = run.call("patient_medications", "GET", "/api/v1/patient/medications", headers=H_PT)
        report["stages"]["patient_medications"] = {"http_status": sc, "seconds": dt, "response": body}
        sc, body, dt = run.call("patient_chat", "POST", "/api/v1/patient/chat", headers=H_PT,
                                json={"message": "What medicines were prescribed?", "consultation_id": cid,
                                      "language": args.language})
        report["stages"]["patient_chat"] = {"http_status": sc, "seconds": dt, "response": body}

        return finish(report, run, t_start, args.label, args.out_dir)


def finish(report, run, t_start, label, out_dir=None):
    report["end_to_end_seconds"] = round(time.perf_counter() - t_start, 2)
    report["finished_at"] = now()
    report["http_calls"] = run.calls
    report["failures"] = run.failures
    report["result"] = "PASS" if not run.failures else "FAIL"
    out = Path(out_dir or ROOT / "reports" / "step_c") / f"{label}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    print(f"{label}: {report['result']}  e2e={report['end_to_end_seconds']}s  failures={len(run.failures)}  -> {out}")
    for f in run.failures:
        print("  FAIL", f["stage"], f["status"], str(f["body"])[:300])


if __name__ == "__main__":
    main()
