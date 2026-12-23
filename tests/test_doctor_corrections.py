"""Usual-dose check, transcript checks, and the doctor's corrections reaching the patient.

Examples are made up for these tests (not taken from any recording).
"""
import uuid

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from src.guardrails.dose_range import dose_range_flags, strength_mg, table_drug
from src.guardrails.transcript_checks import check_transcript, unacknowledged

client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_fix", "X-Doctor-Name": "Dr. Fix"}

# Everyday prescriptions: none of these may be flagged.
TYPICAL = [
    ("Dolo 650", "650 mg"), ("Paracetamol", "500 mg"), ("Paracetamol", "1 g"), ("Pan 40", "40 mg"),
    ("Azithromycin", "500 mg"), ("Telmisartan", "40 mg"), ("Metformin SR", "1000 mg"), ("Metformin", "500mg"),
    ("Ecosprin", "75 mg"), ("Atorvastatin", "20 mg"), ("Thyronorm", "50 mcg"), ("Levothyroxine", "0.1 mg"),
    ("Montelukast", "10 mg"), ("Cetirizine", "10 mg"), ("Ondansetron", "4 mg"), ("Metronidazole", "400 mg"),
    ("Ciprofloxacin", "500 mg"), ("Glimepiride", "2 mg"), ("Amlodipine", "5 mg"), ("Amlodipine", "2.5 mg"),
    ("Vildagliptin", "50 mg"), ("Rosuvastatin", "10 mg"), ("Clopidogrel", "75 mg"), ("Prednisolone", "10 mg"),
    ("Amoxicillin", "500 mg"), ("Cefixime", "200 mg"), ("Ibuprofen", "400 mg"), ("Diclofenac", "50 mg"),
    ("Tramadol", "50 mg"), ("Pregabalin", "75 mg"), ("Gabapentin", "300 mg"), ("Escitalopram", "10 mg"),
    ("Alprazolam", "0.25 mg"), ("Zolpidem", "10 mg"), ("Levetiracetam", "500 mg"), ("Furosemide", "40 mg"),
    ("Spironolactone", "25 mg"), ("Losartan", "50 mg"), ("Metoprolol", "25 mg"), ("Atenolol", "50 mg"),
    ("Hydrochlorothiazide", "12.5 mg"), ("Tamsulosin", "0.4 mg"), ("Warfarin", "5 mg"), ("Digoxin", "0.25 mg"),
]


@pytest.mark.parametrize("name,strength", TYPICAL)
def test_everyday_prescriptions_are_not_flagged(name, strength):
    assert dose_range_flags([{"name": name, "strength": strength}]) == []


@pytest.mark.parametrize("name,strength,suggested", [
    ("Amlodipine", "500 mg", ["5 mg"]),        # "five" heard as "five hundred"
    ("Paracetamol", "6500 mg", ["650 mg"]),
    ("Metformin", "50000 mg", ["500 mg"]),
    ("Thyronorm", "50 mg", ["50 mcg"]),        # mcg said, mg written
    ("Tamsulosin", "400 mg", ["400 mcg"]),
    ("Glimepiride", "200 mg", ["2 mg"]),
    ("Paracetamol", "6.5 mg", ["650 mg"]),     # far below: a lost digit
])
def test_a_dose_ten_hundred_or_thousand_times_off_is_flagged(name, strength, suggested):
    [flag] = dose_range_flags([{"name": name, "strength": strength}])
    assert flag["check"] == "dose_range" and flag["suggestions"] == suggested
    assert flag["value"] == strength and "usual adult single dose" in flag["reason"]


def test_what_the_check_does_not_judge():
    # Combinations, non-weight units, unknown names and a missing name are skipped.
    meds = [{"name": "Telmisartan + Amlodipine", "strength": "40/5 mg"},
            {"name": "Amoxicillin and Clavulanic acid", "strength": "625 mg"},
            {"name": "Insulin glargine", "strength": "10 units"}, {"name": "Vitamin D3", "strength": "60000 IU"},
            {"name": "Ambertai", "strength": "500 mg"}, {"name": None, "strength": "500 mg"},
            {"name": "Paracetamol", "strength": "1 tablet"}]
    assert dose_range_flags(meds) == []
    assert table_drug("pantoprazole") == "pantoprazole" and table_drug("Pan-D") == "pantoprazole"
    assert table_drug("methylprednisolone") == "methylprednisolone"
    assert strength_mg("1,000 mg")[0] == 1000 and strength_mg("500 mcg")[0] == 0.5 and strength_mg("5 ml") is None


def test_daily_methotrexate_is_flagged():
    flags = dose_range_flags([{"name": "Methotrexate", "strength": "7.5 mg", "frequency": "once daily"}])
    assert [f["check"] for f in flags] == ["frequency"]
    assert dose_range_flags([{"name": "Methotrexate", "strength": "7.5 mg", "frequency": "once a week"}]) == []


# ---------------------------------------------------------------- transcript checks

def _turns(*texts, gap=1.0, seconds=4.0):
    out, t = [], 0.0
    for i, text in enumerate(texts):
        out.append({"start": t, "end": t + seconds, "speaker": "Doctor" if i % 2 == 0 else "Patient", "text": text})
        t += seconds + gap
    return out


def test_a_clean_transcript_has_no_findings():
    turns = _turns("Good morning. How is the cough?", "Better, doctor.",
                   "Take cetirizine 10 mg at night for five days.", "Okay, thank you.")
    assert check_transcript(turns, "en", audio_seconds=20) == []


def test_each_irregularity_is_found():
    kinds = lambda turns, lang="en", secs=None: [i["kind"] for i in check_transcript(turns, lang, secs)]
    assert kinds(_turns("thank you thank you thank you thank you", "ok")) == ["repeated_phrase"]
    assert kinds([{"start": 0, "end": 1, "speaker": "Doctor",
                   "text": "take this one now and then that one later with food and water please"}]) == ["speech_rate"]
    assert kinds(_turns("Take it daily.", "Okay.", gap=25)) == ["silence_gap"]
    assert "low_coverage" in kinds(_turns("Take it daily.", "Okay."), secs=120)
    assert kinds(_turns("வணக்கம் டாக்டர் எனக்கு காய்ச்சல் இருக்கு மூன்று நாளா தலைவலி இருக்கு"), "en") == ["language_mismatch"]
    assert kinds(_turns("Good morning doctor, I have had a fever and a headache for three days now"), "ta") == [
        "language_mismatch"]
    assert kinds(_turns("Take 500 every morning after food.", "Okay.")) == ["dose_without_unit"]
    one = [{**t, "speaker": "Doctor"} for t in _turns("a b", "c d", "e f", "g h")]
    assert [(i["kind"], i["severity"]) for i in check_transcript(one, "en")] == [("one_speaker", "info")]


def test_diarizer_turn_times_are_read():
    # The workflow passes the diarizer's turns (start_sec/end_sec), not stored ones.
    turns = [{"start_sec": 0.5, "end_sec": 25.0, "speaker": "Doctor", "text": "Take cetirizine 10 mg at night."},
             {"start_sec": 26.0, "end_sec": 52.0, "speaker": "Patient", "text": "Okay, thank you doctor."}]
    assert check_transcript(turns, "en", audio_seconds=56) == []


def test_new_record_fields_reach_the_doctor_view():
    from api.schemas.consultation import MedicalRecord as ApiRecord
    fields = ApiRecord.model_fields
    assert {"transcript_checks", "transcript_checks_acknowledged", "doctor_corrections"} <= set(fields)


def test_numbers_with_units_or_lab_context_are_not_doses_without_unit():
    turns = _turns("Take paracetamol 500 mg every morning after food.", "My sugar was 180 after food.",
                   "Come back after 2 weeks.", "Okay.")
    assert check_transcript(turns, "en") == []


def test_only_unacknowledged_warnings_block():
    issues = [{"id": "transcript:silence_gap:1", "severity": "warning"},
              {"id": "transcript:one_speaker:2", "severity": "info"}]
    assert [i["id"] for i in unacknowledged(issues, [])] == ["transcript:silence_gap:1"]
    assert unacknowledged(issues, ["transcript:silence_gap:1"]) == []


# ---------------------------------------------------------------- sign-off and the patient portal

def _pending(patient_id, meds, sentence, transcript_checks=None):
    cid = str(uuid.uuid4())
    repo = get_consultation_repository()
    repo.create(cid, "visit.wav", "audio/wav", patient_id=patient_id, language="en")
    record = {"patient_id": patient_id, "medications": meds, "tests": [], "instructions": [],
              "follow_up": {"time": "1 month", "instructions": None}, "warnings": [], "symptoms_mentioned": [],
              "uncertain_items": [], "requires_doctor_review": True, "transcript_checks": transcript_checks or []}
    repo.update_completed(cid, 30.0, [{"speaker": "Doctor", "text": sentence, "start": 0.0, "end": 30.0}],
                          record, {"valid": True}, status="pending_doctor_review")
    return cid


def _review(cid, **body):
    return client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved", **body})


def test_transcript_warnings_need_acknowledging_and_are_kept():
    gap = {"id": "transcript:silence_gap:1", "kind": "silence_gap", "severity": "warning", "message": "gap"}
    sentence = "Take cetirizine 10 mg at night"
    cid = _pending("PT-FIX-" + uuid.uuid4().hex[:6],
                   [{"name": "Cetirizine", "strength": "10 mg", "source_text": sentence}], sentence, [gap])
    r = _review(cid)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["unsupported_items"] == [] and [c["id"] for c in err["transcript_checks"]] == [gap["id"]]
    # Sending a record without the warning does not remove it: it is read from the stored record.
    stored = get_consultation_repository().get_by_id(cid)["medical_record"]
    r = _review(cid, decision="amended", corrected_medical_record={**stored, "transcript_checks": []})
    assert r.status_code == 409
    r = _review(cid, confirmed_unsupported_item_ids=[gap["id"]])
    assert r.status_code == 200, r.text
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert saved["transcript_checks_acknowledged"] == [{"id": gap["id"], "acknowledged_by": "Dr. Fix"}]


def test_the_doctors_corrected_dose_is_what_the_patient_sees():
    pid = "PT-FIX-" + uuid.uuid4().hex[:6]
    sentence = "Amlodipine 500 mg every morning before breakfast"
    heard = {"name": "Amlodipine", "strength": "500 mg", "frequency": "once daily", "timing": "before breakfast",
             "source_text": sentence, "source_speaker": "Doctor"}
    cid = _pending(pid, [heard], sentence)
    r = _review(cid)
    assert r.status_code == 409
    assert [f["id"] for f in r.json()["error"]["unsupported_items"]] == ["amlodipine:dose_range"]

    stored = get_consultation_repository().get_by_id(cid)["medical_record"]
    fixed = {**heard, "strength": "5 mg", "doctor_edits": {"strength": {"from": "500 mg", "to": "5 mg"}}}
    r = _review(cid, decision="amended", corrected_medical_record={**stored, "medications": [fixed]},
                confirmed_unsupported_item_ids=["amlodipine:strength"])
    assert r.status_code == 200, r.text

    headers = {"X-User-Role": "patient", "X-User-Id": pid}
    meds = client.get("/api/v1/patient/medications", headers=headers).json()["medications"]
    assert [(m["medicine_name"], m["strength"]) for m in meds] == [("Amlodipine", "5 mg")]
    reply = client.post("/api/v1/patient/chat", json={"message": "What medicines were prescribed?"},
                        headers=headers).json()["reply"]
    assert "5 mg" in reply and "500 mg" not in reply
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert saved["doctor_corrections"] == [{"medication_index": 0, "medication_name": "Amlodipine",
                                            "field": "strength", "from": "500 mg", "to": "5 mg",
                                            "corrected_by": "Dr. Fix"}]


def test_the_doctor_view_returns_transcript_checks():
    gap = {"id": "transcript:silence_gap:1", "kind": "silence_gap", "severity": "warning", "message": "gap"}
    cid = _pending("PT-FIX-" + uuid.uuid4().hex[:6], [], "Okay.", [gap])
    record = client.get(f"/api/v1/consultations/{cid}", headers=DOCTOR).json()["medical_record"]
    assert record["transcript_checks"] == [gap]
