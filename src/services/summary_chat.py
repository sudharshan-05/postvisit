"""
PostVisit AI - patient chat answered from the doctor-approved summary.

The patient portal's "Ask about your visit" chat. An answer is built in this order
(src/services/patient_service.py handle_chat_query):

  1. Emergency words  -> emergency advice, without the language model.
  2. A request to change, stop or skip a medicine -> refusal, without the language model.
  3. The language model answers from the doctor-approved summary and the signed-off
     record only (this module), in the patient's language.
  4. The answer is checked before the patient sees it (check_answer):
       - every amount with a unit (650 mg, 10 ml) is in the approved record;
       - every medicine named is in the approved record;
       - no instruction to start, stop, skip or change a medicine that the record does not give;
       - a Tamil question gets a Tamil answer.
     A failed check, or no language model, falls back to the fixed answers.

The doctor's corrections reach the chat because the context is the signed-off record
(doctor-corrected medicines) and the summary as the doctor approved or amended it.
"""

import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("postvisit.patient_chat")

DEFAULT_CHAT_BUDGET_SECONDS = 25.0
MAX_ANSWER_CHARS = 1500

SECTION_TITLES = {
    "overview": ("Visit overview", "வருகையின் சுருக்கம்"),
    "symptoms": ("Symptoms discussed", "பேசப்பட்ட அறிகுறிகள்"),
    "medicines": ("Your medicines", "உங்கள் மருந்துகள்"),
    "tests": ("Tests ordered", "பரிந்துரைக்கப்பட்ட சோதனைகள்"),
    "self_care": ("Self-care instructions", "சுய பராமரிப்பு வழிமுறைகள்"),
    "warning_signs": ("Warning signs", "எச்சரிக்கை அறிகுறிகள்"),
    "follow_up": ("Next visit", "அடுத்த வருகை"),
    "not_specified": ("Not specified by the doctor", "மருத்துவர் குறிப்பிடாதவை"),
}

_TAMIL = re.compile(r"[\u0B80-\u0BFF]")
_AMOUNT = re.compile(r"(\d+(?:[.,]\d+)?)\s*(mg|mcg|µg|ug|g|gm|ml|iu|units?|tablets?|tabs?|capsules?|%)(?![a-z])",
                     re.I)
# Directions about a medicine that only the doctor may give. A sentence that gives one about a
# medicine is allowed only if the approved record says the same; "do not stop" is not a direction.
_DIRECTIVES = ["stop", "discontinue", "skip", "double", "increase", "decrease", "reduce", "extra dose",
               "another dose", "switch to", "instead of", "நிறுத்த", "அதிகரி"]
_NEGATION_BEFORE = re.compile(r"(\bnot|n't|\bnever|\bno)\W+(\w+\W+){0,3}$")
_NEGATION_AFTER_TA = re.compile(r"^\S*\s*(\S+\s+)?(வேண்டாம்|கூடாது)")
_MEDICINE_CUES = ["dose", "tablet", "medicine", "medication", "pill", "capsule", " mg", "மருந்து", "மாத்திரை"]


def chat_llm_enabled() -> bool:
    """PATIENT_CHAT_LLM=off keeps the chat on fixed answers (the test suite runs offline)."""
    return os.getenv("PATIENT_CHAT_LLM", "on").strip().lower() not in ("off", "0", "false", "no")


def chat_budget_seconds() -> float:
    try:
        return float(os.getenv("PATIENT_CHAT_LLM_BUDGET_SECONDS") or DEFAULT_CHAT_BUDGET_SECONDS)
    except ValueError:
        return DEFAULT_CHAT_BUDGET_SECONDS


def effective_summary(summary_row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The summary as the doctor released it: the amended version if the doctor amended it."""
    if not summary_row:
        return {}
    content = summary_row.get("reviewed_summary") or summary_row.get("generated_summary") or {}
    return content if isinstance(content, dict) else {}


def _text(v: Any) -> str:
    return str(v).strip() if v not in (None, "", [], {}) else ""


def _med_line(m: Dict[str, Any]) -> str:
    name = m.get("medication_name") or m.get("medicine_name") or m.get("name") or "(name not recorded)"
    parts = [f"{k}: {_text(m.get(k))}" for k in ("strength", "dose", "frequency", "timing", "duration", "route")
             if _text(m.get(k))]
    extra = _text(m.get("instructions") or m.get("notes"))
    return f"- {name}" + (f" ({'; '.join(parts)})" if parts else "") + (f". {extra}" if extra else "")


def build_context(summary: Dict[str, Any], record: Dict[str, Any], doctor: Optional[str]) -> Tuple[str, List[str]]:
    """The approved facts as labelled sections, and the ids of the sections that have content.

    Medicines come from the signed-off record (they carry the doctor's corrections); the
    summary's patient-friendly instructions for each medicine are added after them.
    """
    sections: Dict[str, List[str]] = {k: [] for k in SECTION_TITLES}
    if _text(summary.get("overview")):
        sections["overview"].append(_text(summary["overview"]))
    for s in summary.get("symptoms_discussed") or record.get("symptoms_mentioned") or []:
        if _text(s):
            sections["symptoms"].append(f"- {_text(s)}")

    record_meds = [m for m in record.get("medications") or [] if isinstance(m, dict)]
    summary_meds = [m for m in summary.get("medications") or [] if isinstance(m, dict)]
    for m in record_meds or summary_meds:
        sections["medicines"].append(_med_line(m))
    if record_meds:
        for m in summary_meds:
            if _text(m.get("instructions")):
                sections["medicines"].append(
                    f"  Instructions for {m.get('medication_name') or 'this medicine'}: {_text(m['instructions'])}")

    for t in summary.get("tests_ordered") or record.get("tests") or []:
        if isinstance(t, dict):
            name = t.get("test_name") or t.get("name")
            bits = [b for b in (_text(t.get("timing")), _text(t.get("instructions"))) if b]
            sections["tests"].append(f"- {name}" + (f" ({'; '.join(bits)})" if bits else ""))
        elif _text(t):
            sections["tests"].append(f"- {_text(t)}")
    for s in summary.get("self_care_instructions") or record.get("instructions") or []:
        if _text(s):
            sections["self_care"].append(f"- {_text(s) if not isinstance(s, dict) else _text(s.get('instruction'))}")
    for s in summary.get("warnings_and_precautions") or record.get("warnings") or []:
        if _text(s):
            sections["warning_signs"].append(f"- {_text(s) if not isinstance(s, dict) else _text(s.get('warning'))}")
    follow = summary.get("when_to_visit_again")
    if not _text(follow):
        fu = record.get("follow_up")
        follow = (fu.get("time") or fu.get("instructions")) if isinstance(fu, dict) else fu
    if _text(follow):
        sections["follow_up"].append(_text(follow))
    for s in summary.get("unspecified_or_uncertain_info") or []:
        if _text(s):
            sections["not_specified"].append(f"- {_text(s)}")

    lines = [f"Doctor: {doctor}"] if doctor else []
    present = []
    for key, rows in sections.items():
        if rows:
            present.append(key)
            lines.append(f"[{key}] {SECTION_TITLES[key][0]}")
            lines.extend(rows)
    return "\n".join(lines), present


SYSTEM_PROMPT = """You answer a patient's questions about their own doctor visit for a clinic in India.
You are given RECORD: what the doctor approved for this patient, in labelled sections like [medicines].

Rules:
1. Use only facts in RECORD. Do not add medicines, doses, side effects, diagnoses, test results, general health facts or advice that RECORD does not contain.
2. You may explain an instruction from RECORD in plain words (for example what "after food" means), without adding a new instruction.
3. Never tell the patient to start, stop, skip, increase, decrease or change any medicine. If asked, say only the doctor can decide that.
4. If RECORD does not answer the question, say that it is not in the doctor's notes and that they should ask the doctor. Set "answered_from_record" to false.
5. Name medicines exactly as RECORD names them, with the strength RECORD gives.
6. Answer in {language}. Plain text, no markdown, at most 120 words. Speak to the patient as "you".

Return only JSON: {{"answer": "...", "sections": ["medicines"], "answered_from_record": true}}
"sections" lists the RECORD section ids you used."""


def _amounts(text: str) -> set:
    out = set()
    for num, unit in _AMOUNT.findall(text or ""):
        unit = unit.lower().replace("µg", "mcg").replace("ug", "mcg").replace("gm", "g")
        for word in ("unit", "tablet", "capsule"):
            if unit.startswith(word[:3]):
                unit = word  # "2 tablets" and "2 tablet" are the same amount
        value = float(num.replace(",", "."))
        out.add((round(value, 4), unit))
    return out


def _known_drug_names() -> List[str]:
    from src.guardrails.dose_range import BRANDS, USUAL_SINGLE_DOSE_MG
    return sorted(set(USUAL_SINGLE_DOSE_MG) | set(BRANDS), key=len, reverse=True)


def check_answer(answer: str, context: str, language: str) -> List[str]:
    """Reasons the answer must not be shown; empty if it may be."""
    problems = []
    text, ctx = (answer or "").strip(), (context or "").lower()
    if not text:
        return ["empty answer"]
    if len(text) > MAX_ANSWER_CHARS:
        problems.append("answer too long")
    extra_amounts = _amounts(text) - _amounts(context)
    if extra_amounts:
        problems.append("amounts not in the record: " + ", ".join(f"{v:g} {u}" for v, u in sorted(extra_amounts)))
    lower = text.lower()
    named = []
    for name in _known_drug_names():
        if len(name) > 3 and re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", lower):
            named.append(name)
            if name not in ctx:
                problems.append(f"medicine not in the record: {name}")
    for sentence in re.split(r"(?<=[.!?।])\s+|\n+", lower):
        about_medicine = any(c in sentence for c in _MEDICINE_CUES) or any(n in sentence for n in named)
        if not about_medicine:
            continue
        for phrase in _DIRECTIVES:
            for m in re.finditer(re.escape(phrase), sentence):
                before, after = sentence[:m.start()], sentence[m.end():]
                if _NEGATION_BEFORE.search(before) or _NEGATION_AFTER_TA.search(after) or phrase in ctx:
                    continue
                problems.append(f"medicine direction not in the record: '{phrase}'")
    if language == "ta" and not _TAMIL.search(text):
        problems.append("Tamil question answered without Tamil")
    return problems


def answer_from_summary(question: str, language: str, summary: Dict[str, Any], record: Dict[str, Any],
                        doctor: Optional[str] = None, llm=None) -> Optional[Dict[str, Any]]:
    """An answer checked against the approved record, or None (no record, no model, or a failed check)."""
    if llm is None and not chat_llm_enabled():
        return None
    context, present = build_context(summary or {}, record or {}, doctor)
    if not present:
        return None
    try:
        if llm is None:
            from src.medical_extractor import get_llm_client
            llm = get_llm_client()
        system = SYSTEM_PROMPT.format(language="Tamil (தமிழ்)" if language == "ta" else "English")
        user = f"RECORD:\n{context}\n\nPATIENT QUESTION:\n{question.strip()[:1000]}"
        if hasattr(llm, "generate_json_with_meta"):
            data, meta = llm.generate_json_with_meta(system_prompt=system, user_prompt=user, temperature=0.1,
                                                     max_retries=1, budget_seconds=chat_budget_seconds())
        else:
            data, meta = llm.generate_json(system_prompt=system, user_prompt=user, temperature=0.1), {}
    except Exception as exc:
        logger.warning(f"Patient chat: language model unavailable ({str(exc)[:200]}); using fixed answers.")
        return None
    if not isinstance(data, dict):
        return None
    answer = str(data.get("answer") or "").strip()
    problems = check_answer(answer, context, language)
    if problems:
        logger.warning(f"Patient chat: answer withheld, failed checks: {problems}")
        return {"withheld": True, "problems": problems, "provider": (meta or {}).get("provider")}
    sections = [s for s in (data.get("sections") or []) if s in present]
    titles = [SECTION_TITLES[s][1 if language == "ta" else 0] for s in sections]
    return {"answer": answer, "sections": sections, "section_titles": titles,
            "answered_from_record": bool(data.get("answered_from_record", True)),
            "provider": (meta or {}).get("provider"), "model": (meta or {}).get("model")}
