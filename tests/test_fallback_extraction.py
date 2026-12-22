"""The rule-based fallback must record only what the transcript says."""
import unittest
from unittest.mock import patch

from src.guardrails.grounding_guardrail import check_medications
from src.medical_extractor import _semantic_fallback_extraction, extract_medical_record

EN = ("Take paracetamol 650 mg 3 times a day after food, for 5 days. "
      "Take atorvastatin at night. Come back for a follow-up after one week.")
TA = "பேராசிட்டமால் சிக்ஸ் ஃபிஃப்டி எம்ஜி காலை மற்றும் இரவு சாப்பாடு பிறகு எடுத்துக்கோங்க"


class FallbackExtractionTests(unittest.TestCase):
    def test_no_canned_schedule_or_default_strength(self):
        meds = {m["name"]: m for m in _semantic_fallback_extraction(EN)["medications"]}
        self.assertEqual(meds["Paracetamol"]["strength"], "650 mg")
        # Was "twice daily, morning and night" whatever the doctor said.
        self.assertIsNone(meds["Paracetamol"]["frequency"])
        self.assertIsNone(meds["Paracetamol"]["duration"])
        # Was a default "10 mg" when no strength was said.
        self.assertIsNone(meds["Atorvastatin"]["strength"])

    def test_evidence_is_the_real_sentence(self):
        data = _semantic_fallback_extraction(EN)
        for m in data["medications"]:
            self.assertIn(m["source_text"], EN)
        self.assertEqual(check_medications(data["medications"], EN), [])

    def test_tamil_spoken_strength(self):
        med = _semantic_fallback_extraction(TA)["medications"][0]
        self.assertEqual((med["name"], med["strength"], med["source_text"]), ("Paracetamol", "650 mg", TA))

    def test_unknown_or_misheard_drug_is_not_guessed(self):
        self.assertEqual(_semantic_fallback_extraction("Take Keterizen 10 mg at night.")["medications"], [])

    def test_fallback_record_is_labelled(self):
        with patch("src.medical_extractor.get_llm_client", side_effect=RuntimeError("HTTP 429")):
            info = extract_medical_record(EN)["medical_information"]
        self.assertEqual(info["extraction_provenance"]["method"], "rule_based_fallback")
        self.assertTrue(info["requires_doctor_review"])


class SafetyFieldsSurviveApiMappingTests(unittest.TestCase):
    def test_pipeline_mapping_keeps_safety_fields(self):
        from api.services import pipeline_service
        src = open(pipeline_service.__file__, encoding="utf-8").read()
        for field in ("extraction_provenance", "unsupported_items", "doctor_confirmed_items"):
            self.assertIn(f"{field}=med_info.get(", src)

    def test_consultation_mapping_keeps_safety_fields(self):
        from api.services import consultation_service
        src = open(consultation_service.__file__, encoding="utf-8").read()
        for field in ("extraction_provenance", "unsupported_items", "doctor_confirmed_items"):
            self.assertIn(f"{field}=raw_med.get(", src)


class WorkerGuardrailKeepsSafetyFieldsTests(unittest.TestCase):
    """The worker path re-sanitizes the record in MedicalOutputGuardrail."""

    def test_provenance_kept_and_flags_recomputed(self):
        from src.guardrails.medical_output_guardrail import MedicalOutputGuardrail
        transcript = "Doctor: Take paracetamol 650 mg three times a day for 5 days."
        with patch("src.medical_extractor.get_llm_client", side_effect=RuntimeError("HTTP 429")):
            info = extract_medical_record(transcript)["medical_information"]
        info["medications"].append({"name": "Cefuroxime", "strength": "500 mg", "source_speaker": "Doctor",
                                    "source_text": "Take cefuroxime 500 mg twice a day."})
        res = MedicalOutputGuardrail().validate(raw_output=info, transcript_text=transcript)
        out = res.details["sanitized_data"]
        self.assertEqual(out["extraction_provenance"]["method"], "rule_based_fallback")
        self.assertEqual({f["medication_name"] for f in out["unsupported_items"]}, {"Cefuroxime"})
        self.assertTrue(out["requires_doctor_review"])


if __name__ == "__main__":
    unittest.main()
