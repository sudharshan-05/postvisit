"""
Doses the extraction skipped, and durations given to the wrong medicine
(src/guardrails/dose_coverage.py). Sentences are written for these tests.
"""

import uuid

from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from src.guardrails.dose_coverage import duration_flags, find_unnamed_doses, medication_flags

EN = ("[00:01] Doctor: Take metformin 500 mg after dinner once daily. "
      "[00:09] Doctor: And the, uh, open dip 10 mg every night at bedtime. Take it for thirty days.")
EN_MEDS = [{"name": "Metformin", "strength": "500 mg", "duration": "30 days",
            "source_text": "Take metformin 500 mg after dinner once daily. Take it for thirty days."}]


def test_a_dose_with_a_garbled_name_is_added_unnamed():
    added = find_unnamed_doses(EN_MEDS, EN)
    assert len(added) == 1
    assert added[0]["name"] is None and added[0]["strength"] == "10 mg"
    assert "open dip 10 mg every night" in added[0]["source_text"]  # the doctor's words, as said


def test_doses_with_their_names_are_not_added():
    meds = EN_MEDS + [{"name": "Atorvastatin", "strength": "10 mg"}]
    text = EN.replace("the, uh, open dip", "atorvastatin")
    assert find_unnamed_doses(meds, text) == []


def test_tamil_dose_with_its_name_is_covered():
    text = "மெட்ஃபார்மின் ஃபைவ் ஹண்ட்ரட் எம்ஜி இரவு உணவுக்குப் பிறகு தினமும் எடுத்துக்கொள்ளுங்கள்"
    assert find_unnamed_doses([{"name": "Metformin", "strength": "500 mg"}], text) == []
    assert len(find_unnamed_doses([], text)) == 1


def test_lab_values_and_doses_without_a_schedule_are_not_added():
    assert find_unnamed_doses([], "Your fasting sugar is 180 mg per dl, quite high.") == []
    assert find_unnamed_doses([], "Your sugar 180 mg, take care of your diet.") == []
    assert find_unnamed_doses([], "The tablet has 20 mg in it.") == []


def test_dose_the_extractor_kept_unnamed_is_not_added_twice():
    meds = EN_MEDS + [{"name": None, "strength": "10 mg"}]
    assert find_unnamed_doses(meds, EN) == []


def test_duration_said_after_an_unnamed_dose_is_flagged_on_the_named_one():
    flags = duration_flags(EN_MEDS, EN)
    assert [(f["id"], f["check"]) for f in flags] == [("metformin:duration", "duration")]
    assert "a dose with no medicine name" in flags[0]["reason"]


def test_tamil_duration_said_once_belongs_to_the_last_medicine():
    text = ("மெட்ஃபார்மின் ஃபைவ் ஹண்ட்ரட் எம்ஜி இரவு உணவுக்குப் பிறகு எடுத்துக்கொள்ளுங்கள் "
            "அம்லோடிபைன் ஃபைவ் எம்ஜி காலையில் எடுத்துக்கொள்ளுங்கள் இதை முப்பது நாட்களுக்கு தொடருங்கள்")
    meds = [{"name": "Metformin", "duration": "30 days"}, {"name": "Amlodipine", "duration": "30 days"}]
    flags = duration_flags(meds, text)
    assert [f["id"] for f in flags] == ["metformin:duration"]
    assert "right after Amlodipine" in flags[0]["reason"]


def test_duration_said_for_both_or_said_twice_is_not_flagged():
    meds = [{"name": "Paracetamol", "duration": "5 days"}, {"name": "Cetirizine", "duration": "5 days"}]
    both = "Take paracetamol 650 mg and cetirizine 10 mg, both for five days."
    twice = "Paracetamol 650 mg for five days. Cetirizine 10 mg at night for five days."
    assert duration_flags(meds, both) == []
    assert duration_flags(meds, twice) == []


def test_for_is_not_read_as_four():
    meds = [{"name": "Cetirizine", "duration": "4 days"}, {"name": "Paracetamol", "duration": "4 days"}]
    assert duration_flags(meds, "Paracetamol 650 mg. Cetirizine 10 mg for 30 days.") == []


# ------------------------------------------------------------- sign-off gate
client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_dose", "X-Doctor-Name": "Dr. Dose"}


def test_signoff_needs_a_decision_on_the_duration_flag():
    repo = get_consultation_repository()
    cid = str(uuid.uuid4())
    repo.create(consultation_id=cid, original_filename="dose.wav", media_type="audio/wav")
    text = ("Take metformin 500 mg after dinner once daily. Amlodipine 5 mg every morning before breakfast. "
            "Take it for thirty days.")
    meds = [{"name": "Metformin", "strength": "500 mg", "duration": "30 days", "source_text": text},
            {"name": "Amlodipine", "strength": "5 mg", "duration": "30 days", "source_text": text}]
    repo.update_completed(
        consultation_id=cid, duration_seconds=20.0,
        transcript=[{"speaker": "Doctor", "text": text, "start": 0.0, "end": 20.0}],
        medical_record={"medications": meds, "tests": [], "instructions": [],
                        "follow_up": {"time": None, "instructions": None}, "warnings": [],
                        "symptoms_mentioned": [], "uncertain_items": [], "requires_doctor_review": True},
        validation_result={"valid": True, "errors": [], "warnings": []},
    )
    assert [f["id"] for f in medication_flags(meds, text)] == ["metformin:duration"]
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved"})
    assert r.status_code == 409
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "approved", "confirmed_unsupported_item_ids": ["metformin:duration"]})
    assert r.status_code == 200, r.text
