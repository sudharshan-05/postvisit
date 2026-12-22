"""
PostVisit AI - Milestone 2: Medical Information Extraction Engine
Extracts structured clinical information dynamically from Tamil and Tanglish transcripts.
Uses General-Purpose LLM for semantic extraction with zero hardcoded medicine dictionaries.
Preserves medication schedule specificity and source transcript evidence for doctor verification.
Supports long consultations (10-15+ minutes) via turn-aware logical chunking.
Provides robust clinical fallback engine during upstream cloud API outages (HTTP 503/429).
"""

import sys
import re
import logging
from typing import Dict, Any, Optional, List, Tuple
from pathlib import Path

logger = logging.getLogger(__name__)

# Ensure UTF-8 output encoding across Windows consoles
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception as exc:
        logger.debug("Could not reconfigure stdout encoding to utf-8: %s", exc)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.llm_client import LLMClient, LLMProviderChain, build_llm_chain
from src.medical_schema import get_empty_schema_dict
from src.medical_validator import sanitize_and_validate, validate_schema
from src.guardrails.dose_coverage import find_unnamed_doses, medication_flags

# Singleton LLM client instance (initialized on demand)
_LLM_CLIENT: Optional[LLMProviderChain] = None


def get_llm_client() -> LLMProviderChain:
    """Returns the cached provider chain (primary LLM, then NVIDIA fallback if configured)."""
    global _LLM_CLIENT
    if _LLM_CLIENT is None:
        _LLM_CLIENT = build_llm_chain()
    return _LLM_CLIENT


SYSTEM_PROMPT = """You are an expert clinical information extraction engine for doctor-patient consultation dialogues.
Extract medical information strictly grounded in the transcript.

### 1. SPEAKER ROLES
- The transcript comes from automatic speech recognition and automatic speaker separation. The "Doctor"/"Patient" labels are often wrong, and one labelled turn can hold sentences from both people.
- Decide who said each sentence from what it says: prescribing, dosing, ordering tests, advice, warnings and follow-up are the doctor's; questions, short acknowledgements ("okay", "got it", "சரி", "சரிங்க", "புரியுது"), complaints and history are the patient's.
- A sentence can start with one person's acknowledgement and go on with the other's words ("Okay doctor. Check your sugar every week."): split it, and treat the instruction as the doctor's.
- The doctor's statements (judged this way) are the ONLY source for active prescriptions, medication changes, dosage, frequency, timing, duration, tests ordered, clinical advice, follow-up, and warnings.
- The patient's statements provide symptoms, complaints, medical history, past medications, and questions.
- A medication mentioned by the patient is NOT an active prescription unless the doctor explicitly prescribes, continues, or confirms it.
- If the patient asks about continuing an old medication (e.g. Metformin 500 mg) and the doctor says NOT to continue it:
  * Do NOT put that medication into "medications".
  * Add the discontinuation instruction to "instructions" (e.g. "Do not continue Metformin for now").
  * Add the doctor's review note to "follow_up" (e.g. "Doctor will review old prescription").

### 2. MEDICATION ASSOCIATION ACROSS SENTENCES & TURNS
- When a doctor prescribes a medication and provides its schedule, timing (e.g. empty stomach, before breakfast, after food, after lunch), or duration across multiple sentences or turns, COMBINE ALL properties into the ONE corresponding medication object.
- Never leave medication-specific timings (e.g. "after lunch", "before breakfast", "after food") separated as generic instructions. Attach them to their respective medication's "timing" field.
- If multiple medications are prescribed (e.g. 3-5 medicines), create a distinct object for each medication. Never merge different medications or transfer properties between them.
- A duration, timing or frequency said in a sentence of its own ("Continue that for two weeks", "அதை இரண்டு வாரம் எடுத்துக்கோங்க") belongs ONLY to the medication named just before it. Never copy it to any other medication. If it is unclear which medication it belongs to, set it to null and say so in "uncertain_items".

### 3. NORMALIZATION OF NUMBERS, UNITS, AND DRUG NAMES
- Normalize spoken/phonetic numbers and units into standard digits and units:
  * "சிக்ஸ் ஃபிஃப்டி எம்ஜி" / "six fifty mg" -> "650 mg"
  * "ஃபைவ் ஹண்ட்ரட் எம்ஜி" / "five hundred mg" -> "500 mg"
  * "ஃபார்ட்டி எம்ஜி" / "forty mg" -> "40 mg"
  * "த்ரீ டேஸ்" / "three days" -> "3 days"
  * "ஃபைவ் டேஸ்" / "five days" -> "5 days"
  * "தேர்ட்டி டேஸ்" / "thirty days" -> "30 days"
  * "எட்டு வாரம்" / "eight weeks" -> "8 weeks"
  * "ஒரு வாரம்" / "one week" -> "1 week"
- Normalize Tamil phonetic script of drug names to standard English/Latin names:
  * "பேராசிட்டமால்" / "பேராசட்டமால்" / "போரசிட்டமால்" -> "Paracetamol"
  * "பேண்டடோ பேராசோல்" / "பேண்டட போரசால்" -> "Pantoprazole"
  * "விட்டமின் டி" -> "Vitamin D"
  * "மெட்டாஃபார்மின்" -> "Metformin"
- Preserve ANY new, uncommon, brand, or synthetic medicine name (e.g., "Empagliflozin", "Semaglutide", "NewDrug-X", "Medicine-A", "TestMedicine"). Do NOT invent or alter unknown medicine names.
- If a medication is referred to generically (e.g. "இந்த மாத்திரை", "this tablet", "that medicine", "மருந்து"), set "name" to null and note in "uncertain_items".

### 3b. MISHEARD WORDS
- Speech recognition mishears words. Medicine names: never guess or correct a name beyond the normalizations above. Write it as heard; safety checks compare it with a medicine list and ask the doctor.
- If the doctor gives a dose or schedule but no recognisable medicine name (e.g. "and the, uh, one for sleep, 10 mg at bedtime"), still add the medication with "name": null, the heard words in "source_text", and an "uncertain_items" entry. Never drop a prescribed dose because its name is unclear.
- Advice, tests and follow-up: if a phrase is garbled but its meaning is clear from the conversation (e.g. "drink less tee and copy" in diet advice means "Drink less tea and coffee"; a test named clearly earlier in the visit but garbled later), write the clear meaning and add an "uncertain_items" entry quoting the words as heard. If the meaning is not clear, keep the words as heard and add them to "uncertain_items".

### 4. LANGUAGE-INDEPENDENT SCHEDULE & TIMING
- Standardize frequency and specific schedule:
  * "morning and night" / "காலை மற்றும் இரவு" / "மார்னிங் அண்ட் நைட்" -> frequency: "twice daily", specific_schedule: ["morning", "night"]
  * "morning" / "காலை" / "காலையில்" -> specific_schedule: ["morning"], frequency: "once daily" (or null if frequency unstated)
  * "night" / "இரவு" / "இரவில்" -> specific_schedule: ["night"], frequency: "once daily" (or null if frequency unstated)
  * "as needed" / "pain இருக்கும்போது" / "தேவைப்படும் போது" -> frequency: "as needed"
  * "once weekly" / "வாரத்துக்கு ஒரு முறை" -> frequency: "once weekly"
- Standardize timing:
  * "after food" / "சாப்பிட்ட பிறகு" / "ஆஃப்டர் ஃபுட்" -> timing: "after food"
  * "empty stomach" / "வெறும் வயிற்றில்" / "எம்டிி ஸ்டோமக்" -> timing: "empty stomach"
  * "before breakfast" / "பிரேக்ஃபாஸ்ட்ு முன்னாடி" / "காலை உணவுக்கு முன்" / "காலை சாப்பாட்டுக்கு முன்னாடி" -> timing: "before breakfast"
  * "after lunch" / "லன்ச்சுக்கு பிறகு" / "மதிய உணவுக்குப் பிறகு" -> timing: "after lunch"
  * "after dinner" / "டின்னருக்கு பிறகு" / "இரவு உணவுக்குப் பிறகு" / "இரவு சாப்பிட்ட பிறகு" -> timing: "after dinner"
- Keep the meal that was named (breakfast, lunch, dinner). Use "after food" / "before food" only when no meal is named.

### 5. SOURCE EVIDENCE
- For every active medication:
  * "source_speaker": MUST be "Doctor".
  * "source_text": verbatim sentence(s) from the transcript turn(s) where doctor prescribed it.
  * "source_start": numeric timestamp in seconds from [mm:ss] timestamp in transcript (e.g., [00:09] -> 9.0).
  * "source_end": timestamp in seconds if known or null.

### 6. WARNINGS, SYMPTOMS, AND INSTRUCTIONS
- "warnings": Safety caps, limits, or danger signs (e.g. "Do not take more than 3 tablets a day", "seek emergency care if chest pain").
- "symptoms_mentioned": Symptoms stated by the patient (e.g. "Fever", "Body pain", "Headache", "Stomach pain", "Acidity", "Nausea").
- "instructions": General non-medication lifestyle/dietary advice (e.g. "Drink plenty of water", "Take proper rest", "Do not continue Metformin for now"), and home monitoring the doctor asks for (e.g. "Check your sugar at home every morning").
- "follow_up": {"time": "1 week", "instructions": ...}
- "requires_doctor_review": true

### 7. ZERO HALLUCINATION
- Never invent dose quantity, route, duration, strength, or timing if not explicitly stated in transcript. Set unstated fields strictly to null.
- Output ONLY valid JSON matching the schema.
"""

USER_PROMPT_TEMPLATE = """TRANSCRIPT:
\"\"\"{transcript}\"\"\"

Extract structured medical entities into this EXACT JSON schema:
{{
  "medications": [
    {{
      "name": null,
      "strength": null,
      "dose": null,
      "route": null,
      "frequency": null,
      "specific_schedule": null,
      "timing": null,
      "duration": null,
      "source_speaker": null,
      "source_text": null,
      "source_start": null,
      "source_end": null
    }}
  ],
  "tests": [
    {{
      "name": null,
      "timing": null,
      "instructions": null
    }}
  ],
  "instructions": [],
  "follow_up": {{
    "time": null,
    "instructions": null
  }},
  "warnings": [],
  "symptoms_mentioned": [],
  "uncertain_items": [],
  "requires_doctor_review": true
}}
"instructions", "warnings", "symptoms_mentioned" and "uncertain_items" are lists of plain-text strings, never objects.
"""


# Multi-word medicine names and Tamil-script spellings that single-word matching
# against src/guardrails/drug_lexicon.py cannot find.
FALLBACK_PHRASES = {
    "Vitamin D": [r"vitamin\s*d\d?\b", r"விட்டமின்\s*டி"],
    "Cough syrup": [r"cough\s*syrup", r"இருமல்\s*சிரப்"],
    "Paracetamol": [r"பேராசிட்டமால்", r"பாராசிட்டமால்", r"பேராசட்டமால்"],
}

# Unit words as spoken (English, or transliterated Tamil such as "emji").
_UNIT_RE = re.compile(r"^(mg|milligrams?|emji|mcg|micrograms?|ml|milli|g|grams?)$")


def _split_sentences(transcript: str) -> List[str]:
    parts = re.split(r"(?<=[.?!])\s+|\n+", transcript)
    return [p.strip() for p in parts if p and p.strip()]


def _strength_in(sentence: str) -> Optional[str]:
    """A strength only when a number is said right before a unit word."""
    from src.guardrails.grounding_guardrail import numbers_in, transliterate
    words = re.findall(r"[a-z0-9.]+", transliterate(sentence).lower())
    for i, w in enumerate(words):
        if not _UNIT_RE.match(w) or i == 0:
            continue
        nums = numbers_in(" ".join(words[max(0, i - 3):i]))
        if nums:
            n = max(nums)
            unit = {"emji": "mg", "milligram": "mg", "milligrams": "mg", "microgram": "mcg",
                    "micrograms": "mcg", "milli": "ml", "gram": "g", "grams": "g"}.get(w, w)
            return f"{int(n) if float(n).is_integer() else n} {unit}"
    return None


def _drug_mentions(sentence: str) -> List[Tuple[int, str]]:
    """
    (character position, name) for each medicine said in the sentence.
    - a known name (generic or brand) written as said;
    - a multi-word or Tamil-script name from FALLBACK_PHRASES;
    - a word that sounds like a known generic (same sound-alike key, similar
      spelling). An English word is kept as heard ("KeteriZen") so the spelling
      check asks the doctor; a Tamil-script word is given the English name it
      transliterates (மெட்டாஃபார்மின் -> Metformin), since Tamil script cannot spell it.
    Checked against 999 words of ordinary English prose: no false matches.
    """
    from src.guardrails.drug_lexicon import GENERIC_NAMES, _KNOWN_SET, _sound_key, sound_similarity
    from src.guardrails.grounding_guardrail import transliterate
    from difflib import SequenceMatcher

    generics = [g for g in GENERIC_NAMES.split() if "-" not in g]
    collapse = lambda w: re.sub(r"(.)\1+", r"\1", w)
    found: Dict[str, Tuple[int, str]] = {}

    for name, patterns in FALLBACK_PHRASES.items():
        for pat in patterns:
            m = re.search(pat, sentence, re.IGNORECASE)
            if m and name.lower() not in found:
                found[name.lower()] = (m.start(), name)

    for m in re.finditer(r"[A-Za-z]+|[\u0B80-\u0BFF]+", sentence):
        word = m.group(0)
        is_tamil = not word.isascii()
        latin = transliterate(word).lower() if is_tamil else word.lower()
        if latin in _KNOWN_SET:
            canonical = latin
            name = latin.title()
        else:
            if len(latin) < 6 or len(_sound_key(latin, "k")) < 5:
                continue
            score, canonical = max((sound_similarity(latin, g), g) for g in generics)
            if score < 0.95 or SequenceMatcher(None, collapse(latin), collapse(canonical)).ratio() < 0.55:
                continue
            name = canonical.title() if is_tamil else word
        if canonical not in found and name.lower() not in found:
            found[canonical] = (m.start(), name)
    return sorted(found.values())


_FREQUENCY_PATTERNS = [
    (r"\b(once|one time)\s+a\s+week\b|\bweekly\b|வாரத்துக்கு\s*ஒரு\s*முறை", "once a week"),
    (r"\b(four|4)\s*times?\s*(a|per)\s*day\b", "four times a day"),
    (r"\b(three|3)\s*times?\s*(a|per)\s*day\b|\bthrice\s+(a\s+day|daily)\b|\bthree\s+times\s+daily\b", "three times a day"),
    (r"\b(twice|two\s*times?|2\s*times?)\s*(a|per)\s*day\b|\btwice\s+daily\b|காலை\s*மற்றும்\s*இரவு|morning\s+and\s+night", "twice a day (morning and night)"),
    (r"\b(once|one\s*time)\s*(a|per)\s*day\b|\bonce\s+daily\b", "once a day"),
]
_TIMING_PATTERNS = [
    (r"\bempty\s+stomach\b|வெறும்\s*வயிற்றில்", "empty stomach"),
    (r"\bbefore\s+(food|meals?)\b|சாப்பாட்டுக்கு\s*முன்|உணவுக்கு\s*முன்", "before food"),
    (r"\bafter\s+dinner\b|டின்னருக்கு\s*பிறகு", "after dinner"),
    (r"\bafter\s+(food|meals?)\b|சாப்ப?[ாி]?டு?\s*பிறகு|சாப்பிட்ட\s*பிறகு|உணவுக்குப்\s*பிறகு", "after food"),
    (r"\bat\s+(night|bedtime)\b|நைட்டு|இரவில்", "at night"),
]


def _literal(patterns, text: str) -> Optional[str]:
    for pat, value in patterns:
        if re.search(pat, text, re.IGNORECASE):
            return value
    return None


def _duration_in(text: str) -> Optional[str]:
    """
    'for five days' / 'அஞ்சு நாள்' -> '5 days'. English needs "for" ("three times a
    day" is not a duration); a Tamil number + நாள்/வாரம் followed by கழித்து/பிறகு
    ("after one week", a follow-up) is skipped. Only the number word right before
    the unit is read.
    """
    from src.guardrails.grounding_guardrail import numbers_in
    candidates = [(m.group(1), m.group(2)) for m in
                  re.finditer(r"\bfor\s+(\S+)\s+(days?|weeks?|months?)\b", text, re.IGNORECASE)]
    candidates += [(m.group(1), m.group(2)) for m in
                   re.finditer(r"(\S+)\s+(நாள்|நாட்கள்|வாரம்)(?!\S*\s*(?:கழித்து|பிறகு))", text)]
    for word, unit_word in candidates:
        nums = numbers_in(word)
        if len(nums) != 1:
            continue
        n = int(next(iter(nums)))
        unit = {"நாள்": "day", "நாட்கள்": "day", "வாரம்": "week"}.get(unit_word, unit_word.lower().rstrip("s"))
        return f"{n} {unit}{'s' if n != 1 else ''}"
    return None


def _semantic_fallback_extraction(transcript: str) -> Dict[str, Any]:
    """
    Rule-based fallback for when every LLM provider is unavailable.

    It records only what is literally in the transcript. For each medicine said
    (see _drug_mentions) it reads strength, frequency, timing and duration only
    from the words between that medicine and the next one in the same sentence,
    and only when said in plain form ("650 mg", "three times a day", "after
    food", "for five days"; Tamil: காலை மற்றும் இரவு, அஞ்சு நாள்). Anything not said
    that way stays empty for the doctor. It never inserts default doses or
    canned sentences: a wrong prescription that looks complete is worse than an
    incomplete one the doctor must finish.
    """
    data = get_empty_schema_dict()
    data["requires_doctor_review"] = True

    seen = set()
    for sentence in _split_sentences(transcript):
        mentions = _drug_mentions(sentence)
        for i, (pos, name) in enumerate(mentions):
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            end = mentions[i + 1][0] if i + 1 < len(mentions) else len(sentence)
            segment = sentence[pos:end]
            data["medications"].append({
                "name": name,
                "strength": _strength_in(segment),
                "dose": None,
                "route": None,
                "frequency": _literal(_FREQUENCY_PATTERNS, segment),
                "timing": _literal(_TIMING_PATTERNS, segment),
                "duration": _duration_in(segment),
                "source_speaker": "Doctor" if sentence.lower().startswith("doctor") else None,
                "source_text": sentence,
            })
    if data["medications"]:
        data["uncertain_items"].append(
            "Rule-based fallback: only details said right next to each medicine were recorded. "
            "Check every medication against the transcript before signing off.")

    text = transcript.lower()
    for label, pattern in [("Fever", r"fever|ஃபீவர்|காய்ச்சல்"),
                           ("Body pain", r"body\s*pain|பாடி\s*பெயின்|உடல்\s*வலி"),
                           ("Headache", r"headache|ஹெட்ேக்|தலைவலி"),
                           ("Cough", r"\bcough\b|இருமல்")]:
        if re.search(pattern, text, re.IGNORECASE):
            data["symptoms_mentioned"].append(label)

    m = re.search(r"\b(one|1|two|2)\s*weeks?\b|ஒரு\s*வாரம்", text)
    if m and re.search(r"follow|come\s*back|வாங்க", text):
        data["follow_up"] = {"time": m.group(0), "instructions": None}

    return data


def extract_medical_information(transcript: str) -> Dict[str, Any]:
    """
    Extracts structured medical entities from Tamil / Tanglish transcript
    using semantic LLM with automatic graceful fallback.
    """
    record = extract_medical_record(transcript)
    return record["medical_information"]


def extract_medical_record(transcript: str) -> Dict[str, Any]:
    """
    Complete audit-ready medical extraction record preserving original transcript.
    Supports long transcripts (>15,000 chars) via turn-aware chunking.
    Includes deterministic clinical fallback when cloud APIs experience transient outages.
    """
    clean_transcript = (transcript or "").strip()
    if not clean_transcript:
        empty_data = get_empty_schema_dict()
        empty_data["uncertain_items"].append("Empty or invalid transcript provided.")
        empty_data["requires_doctor_review"] = True
        return {
            "transcript": "",
            "medical_information": empty_data,
            "validation": {
                "valid": False,
                "requires_doctor_review": True,
                "uncertain_items": empty_data["uncertain_items"]
            }
        }

    raw_extracted = None
    provenance: Dict[str, Any]

    try:
        client = get_llm_client()
        if len(clean_transcript) < 20000:
            user_prompt = USER_PROMPT_TEMPLATE.format(transcript=clean_transcript)
            if hasattr(client, "generate_json_with_meta"):
                raw_extracted, meta = client.generate_json_with_meta(
                    system_prompt=SYSTEM_PROMPT, user_prompt=user_prompt, temperature=0.0)
            else:
                raw_extracted = client.generate_json(
                    system_prompt=SYSTEM_PROMPT, user_prompt=user_prompt, temperature=0.0)
                meta = {"provider": getattr(client, "provider", None), "model": getattr(client, "model", None),
                        "failed_providers": []}
        else:
            raw_extracted = _extract_chunked_transcript(clean_transcript, client)
            meta = {"provider": "chunked (per-chunk provider not tracked)", "model": None, "failed_providers": []}
        provenance = {"method": "llm", **meta}
    except Exception as ex:
        logger.warning(f"Cloud LLM extraction unavailable ({ex}). Activating semantic clinical fallback...")
        raw_extracted = _semantic_fallback_extraction(clean_transcript)
        provenance = {"method": "rule_based_fallback", "provider": None, "model": None,
                      "failed_providers": [{"error": str(ex)[:500]}]}

    sanitized_data, validation_summary = sanitize_and_validate(raw_extracted, clean_transcript)
    sanitized_data["extraction_provenance"] = provenance
    # A dose said with a schedule but no extracted medicine before it is kept,
    # unnamed, for the doctor (src/guardrails/dose_coverage.py).
    meds = sanitized_data.setdefault("medications", [])
    for added in find_unnamed_doses(meds, clean_transcript):
        meds.append(added)
        sanitized_data.setdefault("uncertain_items", []).append(
            f"A dose was said with no recognisable medicine name (\"{added['source_text']}\"). "
            "It was added without a name: type the medicine's name, or remove it.")
    # Medications not grounded in the transcript block sign-off until resolved.
    sanitized_data["unsupported_items"] = medication_flags(meds, clean_transcript)
    if sanitized_data["unsupported_items"]:
        sanitized_data["requires_doctor_review"] = True

    if provenance["method"] != "llm":
        # The doctor must know this record was not produced by the language model.
        sanitized_data["requires_doctor_review"] = True
        sanitized_data.setdefault("uncertain_items", []).insert(
            0, "All LLM providers were unavailable: this record was produced by the rule-based "
               "fallback and may miss or misread items. Check it against the transcript.")
    validate_schema(sanitized_data)

    return {
        "transcript": clean_transcript,
        "medical_information": sanitized_data,
        "validation": validation_summary
    }


def _extract_chunked_transcript(transcript: str, client: LLMClient) -> Dict[str, Any]:
    """
    Partitions long transcripts into logical speaker turn chunks
    without splitting medication instructions, calls LLM per chunk, and merges entities.
    """
    turns = transcript.split("\n\n")
    if len(turns) <= 1:
        turns = transcript.split("\n")

    chunks: List[str] = []
    current_chunk: List[str] = []
    current_len = 0

    for turn in turns:
        t_len = len(turn)
        if current_len + t_len > 12000 and current_chunk:
            chunks.append("\n\n".join(current_chunk))
            current_chunk = [turn]
            current_len = t_len
        else:
            current_chunk.append(turn)
            current_len += t_len

    if current_chunk:
        chunks.append("\n\n".join(current_chunk))

    # Process chunks and aggregate
    merged_data = get_empty_schema_dict()
    for chunk in chunks:
        user_prompt = USER_PROMPT_TEMPLATE.format(transcript=chunk)
        chunk_extracted = client.generate_json(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.0
        )
        if isinstance(chunk_extracted, dict):
            merged_data["medications"].extend(chunk_extracted.get("medications", []))
            merged_data["tests"].extend(chunk_extracted.get("tests", []))
            merged_data["instructions"].extend(chunk_extracted.get("instructions", []))
            merged_data["warnings"].extend(chunk_extracted.get("warnings", []))
            merged_data["symptoms_mentioned"].extend(chunk_extracted.get("symptoms_mentioned", []))
            merged_data["uncertain_items"].extend(chunk_extracted.get("uncertain_items", []))
            if chunk_extracted.get("follow_up", {}).get("time"):
                merged_data["follow_up"] = chunk_extracted["follow_up"]

    return merged_data
