"""
Medication grounding guardrail and the sign-off safety gate.

Cases come from the Step C real pipeline run (docs/step_c_pipeline_run.md):
- Tamil run: three medications, all said in the transcript -> no flags.
- English run through the Tamil-only ASR: the LLM invented "Cefuroxime 250 mg"
  from a garbled sentence that says "ten milligrams" -> flagged on name and strength.
"""

import uuid

from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from src.guardrails.grounding_guardrail import check_medications, numbers_in, skeleton

TA_TRANSCRIPT = (
    "சரி கவலைப்பட வேண்டாம் பேராசிட்டமால் சிக்ஸ் ஃபிஃப்டி எம்ஜி காலை மற்றும் இரவு சாப்படு பிறகு "
    "எடுத்துக்கொள்ளுங்கள் அஞ்சு நாள் தொடர்ந்து எடுத்துக்கோங்க மெட்டாஃபார்மின் ஃபைவ் ஹண்ட்ரட் எம்ஜி "
    "டின்னருக்கு பிறகு எடுத்துக்கோங்க நைட்டு விட்டமின் டி கேப்்சூல் வாரத்துக்கு ஒரு முறைய தான் எடுத்துக்கோங்க"
)
TA_MEDS = [
    {"name": "Paracetamol", "strength": "650 mg",
     "source_text": "பேராசிட்டமால் சிக்ஸ் ஃபிஃப்டி எம்ஜி காலை மற்றும் இரவு சாப்படு பிறகு எடுத்துக்கொள்ளுங்கள்"},
    {"name": "Metformin", "strength": "500 mg",
     "source_text": "மெட்டாஃபார்மின் ஃபைவ் ஹண்ட்ரட் எம்ஜி டின்னருக்கு பிறகு எடுத்துக்கோங்க"},
    {"name": "Vitamin D", "strength": None,
     "source_text": "விட்டமின் டி கேப்்சூல் வாரத்துக்கு ஒரு முறைய தான் எடுத்துக்கோங்க"},
]
EN_GARBLED_EVIDENCE = "ஸ் டேக் கேரு ராயஸ் அன் டென் மில்ிலோகிராம்ஸ் ஒன்ஸ் அ டே எட நைட்ஃபர் ஃைவ் ேஸ்"


def test_skeleton_matches_drug_names_across_scripts():
    assert skeleton("Paracetamol") == skeleton("பேராசிட்டமால்")
    assert skeleton("Metformin") == skeleton("மெட்டாஃபார்மின்")


def test_numbers_in_spoken_forms():
    assert 650 in numbers_in("பேராசிட்டமால் சிக்ஸ் ஃபிஃப்டி எம்ஜி")     # "six fifty"
    assert 500 in numbers_in("ஃபைவ் ஹண்ட்ரட் எம்ஜி")                 # "five hundred"
    assert 500 in numbers_in("ஐநூறு மில்லிகிராம்")                    # Tamil word
    assert 650 in numbers_in("take 650 mg")
    assert 650 in numbers_in("six hundred and fifty milligrams")


def test_grounded_tamil_medications_have_no_flags():
    assert check_medications(TA_MEDS, TA_TRANSCRIPT) == []


def test_invented_medication_is_flagged_on_name_and_strength():
    meds = [{"name": "Cefuroxime", "strength": "250 mg", "source_text": EN_GARBLED_EVIDENCE}]
    checks = {f["check"] for f in check_medications(meds, EN_GARBLED_EVIDENCE)}
    assert checks == {"name", "strength"}


def test_missing_or_absent_evidence_is_flagged():
    meds = [{"name": "Amoxicillin", "strength": "500 mg", "source_text": None},
            {"name": "Ibuprofen", "strength": "400 mg", "source_text": "take ibuprofen 400 mg twice daily"}]
    flags = check_medications(meds, "take paracetamol at night")
    assert [f["check"] for f in flags] == ["evidence", "evidence"]
    assert flags[0]["id"] == "amoxicillin:evidence"


# ------------------------------------------------------------- sign-off gate
client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_gate", "X-Doctor-Name": "Dr. Gate"}


def _seed(meds, transcript_text):
    repo = get_consultation_repository()
    cid = str(uuid.uuid4())
    repo.create(consultation_id=cid, original_filename="gate.wav", media_type="audio/wav")
    repo.update_completed(
        consultation_id=cid, duration_seconds=30.0,
        transcript=[{"speaker": "Doctor", "text": transcript_text, "start": 0.0, "end": 30.0}],
        medical_record={"medications": meds, "tests": [], "instructions": [],
                        "follow_up": {"time": None, "instructions": None}, "warnings": [],
                        "symptoms_mentioned": [], "uncertain_items": [], "requires_doctor_review": True},
        validation_result={"valid": True, "errors": [], "warnings": []},
    )
    return cid


INVENTED = {"name": "Cefuroxime", "strength": "250 mg", "source_text": EN_GARBLED_EVIDENCE}


def test_signoff_blocked_while_invented_medication_unresolved():
    cid = _seed(TA_MEDS + [INVENTED], TA_TRANSCRIPT + " " + EN_GARBLED_EVIDENCE)
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved"})
    assert r.status_code == 409, r.text
    body = r.json()["error"]
    assert body["code"] == "UNSUPPORTED_ITEMS_UNRESOLVED"
    assert {f["id"] for f in body["unsupported_items"]} == {"cefuroxime:name", "cefuroxime:strength"}


def test_signoff_allowed_after_doctor_removes_the_item():
    cid = _seed(TA_MEDS + [INVENTED], TA_TRANSCRIPT + " " + EN_GARBLED_EVIDENCE)
    record = get_consultation_repository().get_by_id(cid)["medical_record"]
    record = {**record, "medications": TA_MEDS}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": record})
    assert r.status_code == 200, r.text


def test_signoff_allowed_when_doctor_confirms_each_flag_and_confirmation_is_recorded():
    cid = _seed(TA_MEDS + [INVENTED], TA_TRANSCRIPT + " " + EN_GARBLED_EVIDENCE)
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "approved",
                          "confirmed_unsupported_item_ids": ["cefuroxime:name", "cefuroxime:strength"]})
    assert r.status_code == 200, r.text
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert {c["id"] for c in saved["doctor_confirmed_items"]} == {"cefuroxime:name", "cefuroxime:strength"}
    assert all(c["confirmed_by"] == "Dr. Gate" for c in saved["doctor_confirmed_items"])


# ------------------------------------------------------- misheard drug names
# From the English Step D run: Whisper wrote "cetirizine" as "KeteriZen".
EN_SENTENCE = "Yes, take KeteriZen 10 mg once a day at night, for five days."
MISHEARD = {"name": "KeteriZen", "strength": "10 mg", "source_text": EN_SENTENCE}


def test_misheard_name_is_flagged_with_suggestion():
    flags = check_medications([MISHEARD], EN_SENTENCE)
    assert [(f["id"], f["suggestions"]) for f in flags] == [("keterizen:spelling", ["Cetirizine"])]


def test_known_names_and_brands_are_not_flagged_for_spelling():
    meds = [{"name": n, "source_text": f"take {n} daily"} for n in ("Paracetamol", "Dolo 650", "Pan D", "Losartan")]
    assert [f for f in check_medications(meds, " ".join(m["source_text"] for m in meds)) if f["check"] == "spelling"] == []


def test_signoff_blocked_on_misheard_name_then_allowed_with_doctor_choice():
    cid = _seed([MISHEARD], EN_SENTENCE)
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved"})
    assert r.status_code == 409
    flag = r.json()["error"]["unsupported_items"][0]
    assert flag["check"] == "spelling" and flag["suggestions"] == ["Cetirizine"]

    # What the sign-off panel sends when the doctor clicks "Use Cetirizine".
    record = get_consultation_repository().get_by_id(cid)["medical_record"]
    record = {**record, "medications": [{**MISHEARD, "name": "Cetirizine"}]}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": record,
                          "confirmed_unsupported_item_ids": ["cetirizine:name"]})
    assert r.status_code == 200, r.text
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert saved["medications"][0]["name"] == "Cetirizine"
    assert saved["unsupported_items"] == [] or all(f["id"] == "cetirizine:name" for f in saved["unsupported_items"])


def test_weaker_misspelling_still_gets_the_clear_suggestion():
    # Seen in the end-to-end run: Whisper wrote "Keterize" (sound score 0.89).
    flags = check_medications([{**MISHEARD, "name": "Keterize"}], EN_SENTENCE.replace("KeteriZen", "Keterize"))
    assert [(f["check"], f["suggestions"]) for f in flags] == [("spelling", ["Cetirizine"])]


def test_doctor_types_the_correct_name_for_a_misheard_word():
    # The Tamil model wrote amlodipine as "Ambertai". The panel's name box sends the
    # typed name; the server re-checks it like any other name.
    sentence = "ஆம்பர்டை ஃபைவ் எம்ஜி தினமும் காலை உணவுக்கு முன் எடுத்துக்கொள்ளுங்கள்"
    heard = {"name": "Ambertai", "strength": "5 mg", "source_text": sentence}
    cid = _seed([heard], sentence)
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved"})
    assert r.status_code == 409
    assert [f["id"] for f in r.json()["error"]["unsupported_items"]] == ["ambertai:spelling"]

    record = get_consultation_repository().get_by_id(cid)["medical_record"]

    # A typo in the typed name is caught and answered with the known medicine.
    typo = {**record, "medications": [{**heard, "name": "Amlodipin"}]}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": typo,
                          "confirmed_unsupported_item_ids": ["amlodipin:name"]})
    assert r.status_code == 409
    flags = r.json()["error"]["unsupported_items"]
    assert [(f["id"], f["suggestions"]) for f in flags] == [("amlodipin:spelling", ["Amlodipine"])]

    # The correct name signs off; the doctor's correction is recorded as theirs.
    fixed = {**record, "medications": [{**heard, "name": "Amlodipine"}]}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": fixed,
                          "confirmed_unsupported_item_ids": ["amlodipine:name"]})
    assert r.status_code == 200, r.text
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert saved["medications"][0]["name"] == "Amlodipine"
    assert [(c["id"], c["confirmed_by"]) for c in saved["doctor_confirmed_items"]] == [("amlodipine:name", "Dr. Gate")]


def test_phonetic_fallback_catches_a_changed_ending():
    # Whisper wrote "paracetamon"; the consonant key gives nothing, the weighted
    # phonetic distance gives one clear answer.
    flags = check_medications([{"name": "paracetamon", "strength": "650 mg",
                                "source_text": "take paracetamon 650 mg only when you have fever"}],
                              "take paracetamon 650 mg only when you have fever")
    assert [(f["check"], f["suggestions"]) for f in flags] == [("spelling", ["Paracetamol"])]


def test_no_suggestion_when_two_medicines_sound_equally_close():
    # "Ambertai pin" (amlodipine heard in Tamil) is as close to Ampicillin as to
    # Amlodipine; offering either would invite a sound-alike mix-up. The doctor types it.
    from src.guardrails.drug_lexicon import suggest
    assert suggest("Ambertai") == [] and suggest("Ambertai pin") == []


def test_a_dose_without_a_medicine_name_blocks_signoff():
    sentence = "I am going to open 500 mg every morning before breakfast"
    unnamed = {"name": None, "strength": "500 mg", "source_text": sentence}
    flags = check_medications([unnamed], sentence)
    assert [(f["id"], f["check"], f["suggestions"]) for f in flags] == [("unnamed-1:spelling", "spelling", [])]

    cid = _seed([unnamed], sentence)
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR, json={"decision": "approved"})
    assert r.status_code == 409
    # It cannot be confirmed without a name: the patient would get an unnamed medicine.
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "approved", "confirmed_unsupported_item_ids": ["unnamed-1:spelling"]})
    assert r.status_code == 409
    record = get_consultation_repository().get_by_id(cid)["medical_record"]
    named = {**record, "medications": [{**unnamed, "name": "Amlodipine"}]}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": named,
                          "confirmed_unsupported_item_ids": ["amlodipine:name"]})
    # Named, the misheard "500 mg" is 50 times the usual Amlodipine dose: the usual-dose
    # check runs on the doctor's version too, and suggests the likely value.
    assert r.status_code == 409
    open_flags = r.json()["error"]["unsupported_items"]
    assert [(f["id"], f["suggestions"]) for f in open_flags] == [("amlodipine:dose_range", ["5 mg"])]
    # The doctor corrects the strength; 5 is not in the sentence, which the doctor confirms.
    fixed = {**record, "medications": [{**unnamed, "name": "Amlodipine", "strength": "5 mg",
                                         "doctor_edits": {"strength": {"from": "500 mg", "to": "5 mg"}}}]}
    r = client.post(f"/api/v1/consultations/{cid}/review", headers=DOCTOR,
                    json={"decision": "amended", "corrected_medical_record": fixed,
                          "confirmed_unsupported_item_ids": ["amlodipine:name", "amlodipine:strength"]})
    assert r.status_code == 200, r.text
    saved = get_consultation_repository().get_by_id(cid)["medical_record"]
    assert saved["medications"][0]["strength"] == "5 mg" and "doctor_edits" not in saved["medications"][0]
    assert [(c["field"], c["from"], c["to"]) for c in saved["doctor_corrections"]] == [("strength", "500 mg", "5 mg")]


def test_unknown_name_blocks_without_a_guess():
    # No clear sound-alike: no suggestion, but sign-off still needs the doctor.
    for name in ("Amoxi", "Paracet", "Xyzolin"):
        flags = [f for f in check_medications([{"name": name, "source_text": f"take {name}"}], f"take {name}")
                 if f["check"] == "spelling"]
        assert [(f["id"].split(":")[1], f["suggestions"]) for f in flags] == [("spelling", [])], name
