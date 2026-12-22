"""The rule-based fallback must record only what the transcript says."""
import unittest
from unittest.mock import patch

from src.guardrails.grounding_guardrail import check_medications
from src.medical_extractor import _semantic_fallback_extraction, extract_medical_record

EN = ("Take paracetamol 650 mg 3 times a day after food, for 5 days. "
      "Take atorvastatin at night. Come back for a follow-up after one week.")
TA = "பேராசிட்டமால் சிக்ஸ் ஃபிஃப்டி எம்ஜி காலை மற்றும் இரவு சாப்பாடு பிறகு எடுத்துக்கோங்க"


class FallbackExtractionTests(unittest.TestCase):
    def test_details_are_read_from_the_words_said_not_canned(self):
        meds = {m["name"]: m for m in _semantic_fallback_extraction(EN)["medications"]}
        # Was a canned "twice daily, morning and night" whatever the doctor said.
        p = meds["Paracetamol"]
        self.assertEqual((p["strength"], p["frequency"], p["timing"], p["duration"]),
                         ("650 mg", "three times a day", "after food", "5 days"))
        # Nothing said about atorvastatin's strength or schedule: stays empty
        # (was a default "10 mg", once daily, at bedtime).
        a = meds["Atorvastatin"]
        self.assertEqual((a["strength"], a["frequency"], a["duration"]), (None, None, None))
        self.assertEqual(a["timing"], "at night")

    def test_follow_up_is_not_read_as_a_duration(self):
        text = "Take paracetamol 650 mg three times a day. Come back after one week."
        self.assertIsNone(_semantic_fallback_extraction(text)["medications"][0]["duration"])
        ta = "விட்டமின் டி கேப்சூல் வாரத்துக்கு ஒரு முறை எடுத்துக்கோங்க ஒரு வாரம் கழித்து திருப்பி வாங்க"
        vit = _semantic_fallback_extraction(ta)["medications"][0]
        self.assertEqual((vit["name"], vit["frequency"], vit["duration"]), ("Vitamin D", "once a week", None))

    def test_two_medicines_in_one_sentence_keep_their_own_details(self):
        text = "Take paracetamol 650 mg three times a day and cetirizine 10 mg once a day at night."
        meds = {m["name"]: m for m in _semantic_fallback_extraction(text)["medications"]}
        self.assertEqual((meds["Paracetamol"]["strength"], meds["Paracetamol"]["frequency"]), ("650 mg", "three times a day"))
        self.assertEqual((meds["Cetirizine"]["strength"], meds["Cetirizine"]["frequency"]), ("10 mg", "once a day"))

    def test_evidence_is_the_real_sentence(self):
        data = _semantic_fallback_extraction(EN)
        for m in data["medications"]:
            self.assertIn(m["source_text"], EN)
        self.assertEqual(check_medications(data["medications"], EN), [])

    def test_tamil_spoken_strength(self):
        med = _semantic_fallback_extraction(TA)["medications"][0]
        self.assertEqual((med["name"], med["strength"], med["source_text"]), ("Paracetamol", "650 mg", TA))

    def test_misheard_drug_is_kept_as_heard_and_flagged(self):
        # Not renamed to a guess: kept as heard; the spelling check asks the doctor.
        text = "Take KeteriZen 10 mg at night."
        meds = _semantic_fallback_extraction(text)["medications"]
        self.assertEqual([m["name"] for m in meds], ["KeteriZen"])
        flags = check_medications(meds, text)
        self.assertEqual([(f["check"], f.get("suggestions")) for f in flags], [("spelling", ["Cetirizine"])])

    def test_ordinary_words_are_not_medicines(self):
        text = "The doctor receives the report and recommends rest, water and a follow-up visit."
        self.assertEqual(_semantic_fallback_extraction(text)["medications"], [])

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
