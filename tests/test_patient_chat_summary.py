"""Patient chat answered from the doctor-approved summary (src/services/summary_chat.py).
Examples are made up for these tests (not taken from any recording)."""
import uuid

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from api.repositories.summary_repository import get_summary_repository
from src.services import summary_chat
from src.services.summary_chat import build_context, check_answer, effective_summary

client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_chat", "X-Doctor-Name": "Dr. Chat"}

GENERATED = {"overview": "AI draft overview.", "medications": [
    {"medication_name": "Amlodipine", "strength": "5 mg", "frequency": "once daily", "timing": "before breakfast",
     "instructions": "Take one tablet every morning before breakfast."}],
    "tests_ordered": [{"test_name": "HbA1c", "timing": "before the next visit"}],
    "self_care_instructions": ["Walk for 30 minutes a day."], "warnings_and_precautions": ["Severe dizziness."],
    "when_to_visit_again": "After 1 month"}
AMENDED = {**GENERATED, "overview": "Your blood pressure is high; the doctor started Amlodipine.",
           "self_care_instructions": ["Walk for 30 minutes a day.", "Eat less salt."]}


class FakeLLM:
    def __init__(self, answer=None, sections=("medicines",), covered=True, fail=False):
        self.answer, self.sections, self.covered, self.fail = answer, list(sections), covered, fail
        self.prompts = []

    def generate_json_with_meta(self, system_prompt, user_prompt, **kw):
        self.prompts.append(user_prompt)
        if self.fail:
            raise RuntimeError("All LLM providers failed: timed out")
        return ({"answer": self.answer, "sections": self.sections, "answered_from_record": self.covered},
                {"provider": "fake", "model": "m"})


@pytest.fixture
def released():
    """A signed-off consultation (Amlodipine corrected by the doctor from 500 mg to 5 mg) with an
    approved, amended summary."""
    pid = "PT-CHAT-" + uuid.uuid4().hex[:6]
    cid = str(uuid.uuid4())
    repo = get_consultation_repository()
    repo.create(cid, "visit.wav", "audio/wav", patient_id=pid, language="en")
    record = {"patient_id": pid, "medications": [
        {"name": "Amlodipine", "strength": "5 mg", "frequency": "once daily", "timing": "before breakfast",
         "duration": "30 days"}], "tests": [], "instructions": [], "warnings": [], "symptoms_mentioned": [],
        "follow_up": {"time": "1 month"}, "uncertain_items": [],
        "doctor_review": {"decision": "amended", "reviewed_by": "Dr. Chat"},
        "doctor_corrections": [{"medication_name": "Amlodipine", "field": "strength", "from": "500 mg", "to": "5 mg"}]}
    repo.update_completed(cid, 30.0, [{"speaker": "Doctor", "text": "x", "start": 0, "end": 30}], record,
                          {"valid": True}, status="completed")
    srepo = get_summary_repository()
    s = srepo.create_summary(cid, "en", GENERATED)
    srepo.save_doctor_review(s["id"], "Dr. Chat", "amended", corrected_summary=AMENDED)
    return {"pid": pid, "cid": cid, "headers": {"X-User-Role": "patient", "X-User-Id": pid}}


def _ask(released, message, language="en"):
    r = client.post("/api/v1/patient/chat", headers=released["headers"],
                    json={"message": message, "consultation_id": released["cid"], "language": language})
    assert r.status_code == 200, r.text
    return r.json()


def _use(monkeypatch, llm):
    monkeypatch.setenv("PATIENT_CHAT_LLM", "on")
    monkeypatch.setattr("src.medical_extractor.get_llm_client", lambda: llm)
    return llm


def test_the_answer_comes_from_the_approved_summary(monkeypatch, released):
    llm = _use(monkeypatch, FakeLLM("Take Amlodipine 5 mg once a day before breakfast, for 30 days."))
    body = _ask(released, "How do I take my blood pressure tablet?")
    assert body["reply"].startswith("Take Amlodipine 5 mg")
    assert body["context_used"]["answered_by"] == "language_model"
    assert body["cited_sections"] == ["Your medicines"]
    # The model saw the doctor's amended summary and the corrected record, not the AI draft.
    prompt = llm.prompts[0]
    assert "Eat less salt." in prompt and "AI draft overview." not in prompt
    assert "5 mg" in prompt and "500 mg" not in prompt


def test_an_answer_with_a_dose_not_in_the_record_is_withheld(monkeypatch, released):
    _use(monkeypatch, FakeLLM("Take Amlodipine 500 mg every morning."))
    body = _ask(released, "When should I take my medicine?")
    assert body["context_used"]["answered_by"] == "fixed_answers"
    assert "amounts not in the record: 500 mg" in body["context_used"]["answer_withheld_by_checks"]
    assert "5 mg" in body["reply"] and "500 mg" not in body["reply"]


def test_an_answer_naming_another_medicine_or_telling_to_stop_is_withheld(monkeypatch, released):
    _use(monkeypatch, FakeLLM("You can stop Amlodipine and take Telmisartan instead."))
    body = _ask(released, "Is there another tablet for blood pressure?")
    problems = body["context_used"]["answer_withheld_by_checks"]
    assert any("telmisartan" in p for p in problems) and any("stop" in p for p in problems)
    assert body["context_used"]["answered_by"] == "fixed_answers"


def test_when_the_model_is_down_the_fixed_answers_are_used(monkeypatch, released):
    _use(monkeypatch, FakeLLM(fail=True))
    body = _ask(released, "What medicines were prescribed?")
    assert body["context_used"]["answered_by"] == "fixed_answers"
    assert "Amlodipine" in body["reply"] and "5 mg" in body["reply"]


def test_emergencies_and_dose_changes_never_reach_the_model(monkeypatch, released):
    llm = _use(monkeypatch, FakeLLM("anything"))
    assert "108" in _ask(released, "I have chest pain right now")["reply"]
    body = _ask(released, "Can I stop my medicine?")
    assert "must not change" in body["reply"] and llm.prompts == []


def test_a_tamil_question_gets_a_tamil_answer_or_the_fixed_tamil_one(monkeypatch, released):
    _use(monkeypatch, FakeLLM("Take Amlodipine 5 mg before breakfast."))
    body = _ask(released, "எனது மருந்துகளை எப்போது எடுக்க வேண்டும்?", language="ta")
    assert body["context_used"]["answered_by"] == "fixed_answers"
    _use(monkeypatch, FakeLLM("Amlodipine 5 mg மாத்திரையை தினமும் காலை உணவுக்கு முன் எடுக்கவும்."))
    body = _ask(released, "எனது மருந்துகளை எப்போது எடுக்க வேண்டும்?", language="ta")
    assert body["context_used"]["answered_by"] == "language_model"
    assert body["cited_sections"] == ["உங்கள் மருந்துகள்"]


def test_a_question_the_record_does_not_cover_is_said_so(monkeypatch, released):
    _use(monkeypatch, FakeLLM("Your doctor's notes do not say this. Please ask your doctor.", sections=(),
                              covered=False))
    body = _ask(released, "Can I drink coffee?")
    assert body["context_used"]["answered_by"] == "language_model"
    assert "ask your doctor" in body["reply"]


def test_an_unreviewed_record_is_never_sent_to_the_model(monkeypatch):
    llm = _use(monkeypatch, FakeLLM("anything"))
    pid = "PT-CHAT-" + uuid.uuid4().hex[:6]
    cid = str(uuid.uuid4())
    repo = get_consultation_repository()
    repo.create(cid, "v.wav", "audio/wav", patient_id=pid, language="en")
    repo.update_completed(cid, 30.0, [], {"medications": [{"name": "Amlodipine", "strength": "5 mg"}]},
                          {"valid": True}, status="pending_doctor_review")
    r = client.post("/api/v1/patient/chat", headers={"X-User-Role": "patient", "X-User-Id": pid},
                    json={"message": "What medicines?", "consultation_id": cid})
    assert r.status_code == 200 and llm.prompts == [] and "Amlodipine" not in r.json()["reply"]


def test_the_portal_summary_uses_the_doctors_amended_text(released):
    assert effective_summary({"generated_summary": GENERATED, "reviewed_summary": AMENDED}) == AMENDED
    assert effective_summary({"generated_summary": GENERATED, "reviewed_summary": None}) == GENERATED


def test_context_sections_and_checks():
    context, present = build_context(AMENDED, {}, "Dr. Chat")
    assert present == ["overview", "medicines", "tests", "self_care", "warning_signs", "follow_up"]
    assert check_answer("Walk for 30 minutes a day and eat less salt.", context, "en") == []
    assert check_answer("Do not stop Amlodipine 5 mg without asking your doctor.", context, "en") == []
    assert check_answer("Take 2 tablets of Amlodipine.", context, "en") == ["amounts not in the record: 2 tablet"]
    assert check_answer("", context, "en") == ["empty answer"]


def test_the_chat_model_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("PATIENT_CHAT_LLM", "off")
    assert summary_chat.answer_from_summary("q", "en", AMENDED, {}) is None
