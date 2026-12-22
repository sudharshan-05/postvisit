"""
An LLM answer with list items in a different shape must not fail the record.

Seen in the end-to-end run of 23 Dec 2026: Groq's daily quota ran out, the NVIDIA
fallback model answered, and it returned uncertain_items as objects
({"field": ..., "issue": ...}). The strict schema in MedicalOutputGuardrail then
failed the whole consultation before the doctor could see it.
"""

from unittest.mock import patch

from src.guardrails.medical_output_guardrail import MedicalOutputGuardrail
from src.medical_extractor import extract_medical_record
from src.medical_validator import _as_text

TRANSCRIPT = "[00:01] Doctor: Take paracetamol 650 mg three times a day after food for 5 days."
ANSWER = {
    "medications": [{"name": "Paracetamol", "strength": "650 mg", "frequency": "three times a day",
                     "timing": "after food", "duration": "5 days", "source_speaker": "Doctor",
                     "source_text": "Take paracetamol 650 mg three times a day after food for 5 days."}],
    "tests": [], "instructions": [{"text": "Drink plenty of water"}],
    "follow_up": {"time": None, "instructions": None}, "warnings": [],
    "symptoms_mentioned": [],
    "uncertain_items": [{"field": "medications[0].strength", "issue": "Heard unclearly. Doctor should confirm."},
                        ["two", "parts"], "plain text"],
    "requires_doctor_review": True,
}


class _Client:
    def generate_json_with_meta(self, system_prompt, user_prompt, temperature=0.0):
        return ANSWER, {"provider": "nvidia", "model": "test-model", "failed_providers": []}


def test_object_items_become_text_and_the_record_passes_the_guardrail():
    with patch("src.medical_extractor.get_llm_client", return_value=_Client()):
        info = extract_medical_record(TRANSCRIPT)["medical_information"]
    assert all(isinstance(u, str) for u in info["uncertain_items"])
    assert any("field: medications[0].strength" in u and "Heard unclearly" in u for u in info["uncertain_items"])
    assert info["instructions"] == ["Drink plenty of water"]

    res = MedicalOutputGuardrail().validate(raw_output=info, transcript_text=TRANSCRIPT)
    assert res.passed, res.message


def test_as_text_shapes():
    assert _as_text("  a note ") == "a note"
    assert _as_text({"note": "kept as heard", "field": "tests[0]"}) == "kept as heard; field: tests[0]"
    assert _as_text(["a", None, "b"]) == "a; b"
