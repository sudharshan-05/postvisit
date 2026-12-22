"""Patients see only doctor-signed-off records, and nothing the doctor did not say."""
import uuid

from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository

client = TestClient(app)


def _consultation(patient_id, medications, signed_off):
    cid = str(uuid.uuid4())
    repo = get_consultation_repository()
    repo.create(cid, "visit.wav", "audio/wav", patient_id=patient_id, language="en")
    record = {"patient_id": patient_id, "medications": medications, "follow_up": {"time": "1 week", "instructions": None}}
    if signed_off:
        record["doctor_review"] = {"reviewed_by": "Dr. Kavitha", "decision": "approved"}
    repo.update_completed(cid, 60.0, [], record, {"valid": True},
                          status="completed" if signed_off else "pending_doctor_review")
    return cid


def _get(path, pid):
    return client.get(path, headers={"X-User-Role": "patient", "X-User-Id": pid})


def _chat(pid, message):
    return client.post("/api/v1/patient/chat", json={"message": message},
                       headers={"X-User-Role": "patient", "X-User-Id": pid}).json()["reply"]


def test_unreviewed_record_is_not_shown_to_patient():
    pid = "PT-GATE-" + uuid.uuid4().hex[:6]
    _consultation(pid, [{"name": "Unreviewedmab", "strength": "5 mg"}], signed_off=False)
    assert _get("/api/v1/patient/medications", pid).json()["medications"] == []
    assert "Unreviewedmab" not in _chat(pid, "What medicines were prescribed?")
    assert "Unreviewedmab" not in str(_get("/api/v1/patient/recovery-plan", pid).json())


def test_missing_fields_are_not_invented():
    pid = "PT-GATE-" + uuid.uuid4().hex[:6]
    _consultation(pid, [{"name": "Thyroxine", "strength": "50 mcg"}], signed_off=True)
    med = _get("/api/v1/patient/medications", pid).json()["medications"][0]
    # Was "Daily", "After food", "Ongoing", "Oral" when the doctor said nothing.
    assert (med["frequency"], med["timing"], med["duration"], med["route"]) == (None, None, None, None)
    reply = _chat(pid, "What medicines were prescribed?")
    assert "Thyroxine" in reply and "after food" not in reply.lower()
    assert "ask your doctor" in reply.lower()


def test_chat_names_the_reviewing_doctor_and_reads_follow_up():
    pid = "PT-GATE-" + uuid.uuid4().hex[:6]
    _consultation(pid, [{"name": "Paracetamol", "strength": "650 mg", "frequency": "three times a day"}], signed_off=True)
    reply = _chat(pid, "Summarise my last visit")
    assert "Ramanathan" not in reply and "Dr. Kavitha" in reply
    assert "1 week" in reply and "{" not in reply


def test_a_record_with_an_unnamed_medicine_does_not_break_patient_pages():
    # Sign-off now refuses a medicine without a name; an older record may still hold one.
    pid = "PT-GATE-" + uuid.uuid4().hex[:6]
    _consultation(pid, [{"name": None, "strength": "500 mg"}, {"name": "Metformin", "strength": "500 mg"}],
                  signed_off=True)
    for path in ("/api/v1/patient/last-visit", "/api/v1/patient/visits/last", "/api/v1/patient/medications",
                 "/api/v1/patient/overview", "/api/v1/patient/recovery-plan"):
        r = _get(path, pid)
        assert r.status_code == 200, (path, r.status_code, r.text[:300])
    names = [m["medicine_name"] for m in _get("/api/v1/patient/medications", pid).json()["medications"]]
    assert "Metformin" in names and any("ask your doctor" in n for n in names)
