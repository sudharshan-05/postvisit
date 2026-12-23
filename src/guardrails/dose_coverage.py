"""
PostVisit AI - doses the extraction missed, and durations given to the wrong medicine.

Two deterministic checks on the extracted medications against the transcript.

1. find_unnamed_doses: a strength said together with a schedule ("... 500 mg every
   morning before breakfast") with no extracted medicine named just before it.
   When speech recognition garbles the name ("Amlodipine 5 mg" came out as "I am
   going to open 500 mg"), the language model tends to skip the whole sentence,
   so a prescribed medicine disappears from the record without any warning. Such
   a dose is added as a medication with no name. The grounding check then blocks
   sign-off until the doctor types the name or removes it: a false addition costs
   one click, a silently dropped prescription is never seen.

2. duration_flags: a duration said once ("for thirty days") belongs to the
   medicine (or unnamed dose) said last before it, as in the rule-based relation
   step of medication extraction (n2c2 2018 track 2, where rule-based linking beat
   a learned model for most attributes). A medication given such a duration that
   was said right after something else gets a "duration" flag. Nothing is changed.

Both work on Tamil-script and English text, with numbers in words or digits.
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from src.guardrails.grounding_guardrail import (_EN_NUMBERS, _word_value, check_medications, name_in_evidence,
                                                numbers_in)

_TOKEN = re.compile(r"[\w\u0B80-\u0BFF]+")
_PREFIX = re.compile(r"\[\d{1,2}:\d{2}\]\s*(Doctor|Patient|Unknown|SPEAKER_\d+)\s*:", re.I)

_DOSE_UNITS = {"mg", "mgs", "milligram", "milligrams", "mcg", "microgram", "micrograms", "ml",
               "எம்ஜி", "மில்லிகிராம்", "மில்லி", "எம்எல்"}
_ML_UNITS = {"ml", "எம்எல்"}
_LAB_AFTER = {"dl", "decilitre", "deciliter", "டிஎல்"}
_LAB_WORDS = re.compile(r"^(sugar|glucose|hba1c|cholesterol|bp|pressure|level|levels|report|test|reading|"
                        r"சுகர|ஷுகர|ரிப்போர்ட|டெஸ்ட)")
_SCHEDULE = re.compile(r"^(every|daily|once|twice|thrice|morning|night|bedtime|before|after|breakfast|lunch|"
                       r"dinner|food|meals?|times|take|sos|needed|weekly|தினமும|காலை|இரவு|மதிய|வேளை|முறை|"
                       r"எடுத்து|சாப்பிட|சாப்பாட்டு|உணவு|நைட|மார்னிங|டெய்லி)")
# Tamil stems without the final virama, so case endings match (நாட்கள + ுக்கு).
_UNIT_KIND = (("நாள", "day"), ("நாட்கள", "day"), ("டேஸ", "day"), ("day", "day"),
              ("வார", "week"), ("week", "week"), ("மாத", "month"), ("மாச", "month"), ("month", "month"))
_BOTH = re.compile(r"^(both|all|each|இரண்டையும|ரெண்டையும|எல்லா)")

NAME_LOOKBACK = 6    # tokens before a dose where its medicine name is expected
SCHEDULE_WINDOW = 6  # tokens around a dose that must hold a schedule word


class _Text:
    """Lower-cased tokens of a transcript, with their spans in the original text."""

    def __init__(self, transcript: str):
        text = _PREFIX.sub(" ", unicodedata.normalize("NFC", transcript or ""))
        self.text = re.sub(r"(\d)(mg|mcg|ml)\b", r"\1 \2", text, flags=re.I)  # "500mg" -> "500 mg"
        matches = list(_TOKEN.finditer(self.text))
        self.tokens = [m.group().lower() for m in matches]
        self.spans = [m.span() for m in matches]

    def joined(self, start: int, end: int) -> str:
        return " ".join(self.tokens[max(0, start):max(0, end)])

    def original(self, start: int, end: int) -> str:
        start, end = max(0, start), min(len(self.spans), end)
        return self.text[self.spans[start][0]:self.spans[end - 1][1]].strip() if start < end else ""


def _is_number_token(tok: str) -> bool:
    if re.fullmatch(r"\d+(\.\d+)?", tok):
        return True
    if tok.isascii():
        # Exact words only: the sound-based match used for Tamil script would read "for" as "four".
        return tok in _EN_NUMBERS
    return _word_value(tok) is not None


def _number_run_before(tokens: List[str], end: int) -> Tuple[int, Optional[float]]:
    """Start index and value of the run of number words or digits ending just before `end`."""
    start = end
    while start > 0 and end - start < 4 and _is_number_token(tokens[start - 1]):
        start -= 1
    if start == end:
        return end, None
    values = numbers_in(" ".join(tokens[start:end]))
    return start, (max(values) if values else None)


def _dose_mentions(t: _Text) -> List[Dict[str, Any]]:
    out = []
    for i, tok in enumerate(t.tokens):
        if tok not in _DOSE_UNITS:
            continue
        start, value = _number_run_before(t.tokens, i)
        if not value or value <= 0:
            continue
        if i + 1 < len(t.tokens) and t.tokens[i + 1] in _LAB_AFTER:
            continue
        if any(_LAB_WORDS.match(x) for x in t.tokens[max(0, start - 3):start]):
            continue
        if not any(_SCHEDULE.match(x) for x in t.tokens[max(0, start - SCHEDULE_WINDOW):i + 1 + SCHEDULE_WINDOW]):
            continue
        out.append({"start": start, "unit_index": i, "value": value, "unit": "ml" if tok in _ML_UNITS else "mg"})
    return out


def _strength_value(strength: Optional[str]) -> Optional[float]:
    m = re.search(r"\d+(?:\.\d+)?", strength or "")
    return float(m.group()) if m else None


def _unnamed_mentions(medications: List[Dict[str, Any]], t: _Text) -> List[Dict[str, Any]]:
    """Dose mentions with no extracted medicine named just before them."""
    names = [m.get("name") for m in medications or [] if m.get("name")]
    return [d for d in _dose_mentions(t)
            if not any(name_in_evidence(n, t.joined(d["start"] - NAME_LOOKBACK, d["start"])) for n in names)]


def find_unnamed_doses(medications: List[Dict[str, Any]], transcript: str) -> List[Dict[str, Any]]:
    """Medications to add, with no name, for doses said with a schedule but no extracted name before them."""
    t = _Text(transcript)
    kept_unnamed = {_strength_value(m.get("strength")) for m in medications or [] if not m.get("name")}
    added: List[Dict[str, Any]] = []
    for d in _unnamed_mentions(medications, t):
        if d["value"] in kept_unnamed:  # the extractor already kept it without a name
            continue
        kept_unnamed.add(d["value"])
        value = int(d["value"]) if float(d["value"]).is_integer() else d["value"]
        added.append({
            "name": None, "strength": f"{value} {d['unit']}", "dose": None, "route": None, "frequency": None,
            "specific_schedule": None, "timing": None, "duration": None, "source_speaker": "Doctor",
            "source_text": t.original(d["start"] - NAME_LOOKBACK, d["unit_index"] + 1 + SCHEDULE_WINDOW),
            "source_start": None, "source_end": None,
        })
    return added


def _duration_value(duration: Optional[str]) -> Optional[Tuple[float, str]]:
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*(day|week|month)", (duration or "").lower())
    return (float(m.group(1)), m.group(2)) if m else None


def _unit_kind(token: str) -> Optional[str]:
    return next((kind for prefix, kind in _UNIT_KIND if token.startswith(prefix)), None)


def _duration_mentions(tokens: List[str], value: float, kind: str) -> List[int]:
    return [i for i, tok in enumerate(tokens)
            if _unit_kind(tok) == kind and _number_run_before(tokens, i)[1] == value]


def _last_name_position(name: str, tokens: List[str], before: int) -> Optional[int]:
    for j in range(before - 1, -1, -1):
        if name_in_evidence(name, " ".join(tokens[j:min(j + 3, before)])):
            return j
    return None


def duration_flags(medications: List[Dict[str, Any]], transcript: str) -> List[Dict[str, Any]]:
    """
    "duration" flags (same shape as check_medications) for medications given a
    duration that was said only once, right after a different medicine or an
    unnamed dose.
    """
    t = _Text(transcript)
    unnamed_at = [d["start"] for d in _unnamed_mentions(medications, t)]
    groups: Dict[Tuple[float, str], List[int]] = {}
    for idx, med in enumerate(medications or []):
        d = _duration_value(med.get("duration"))
        if d and med.get("name"):
            groups.setdefault(d, []).append(idx)
    flags = []
    for (value, kind), idxs in groups.items():
        mentions = _duration_mentions(t.tokens, value, kind)
        if len(mentions) != 1:
            continue
        at = mentions[0]
        if any(_BOTH.match(x) for x in t.tokens[max(0, at - 6):at + 3]):
            continue
        positions = {i: _last_name_position(medications[i]["name"], t.tokens, at) for i in idxs}
        if any(p is None for p in positions.values()):
            continue  # a name not found: no basis to judge
        owner = max(positions, key=positions.get)
        later_unnamed = [u for u in unnamed_at if positions[owner] < u < at]
        for idx in idxs:
            if idx == owner and not later_unnamed:
                continue
            name = medications[idx]["name"]
            after = "a dose with no medicine name" if later_unnamed else medications[owner]["name"]
            flags.append({
                "id": f"{re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')}:duration",
                "medication_index": idx, "medication_name": name, "check": "duration",
                "value": medications[idx].get("duration"),
                "reason": f"'{medications[idx].get('duration')}' is said once in the recording, right after "
                          f"{after}. Check whether it applies to {name}.",
            })
    return flags


def medication_flags(medications: List[Dict[str, Any]], transcript: str) -> List[Dict[str, Any]]:
    """Every sign-off flag for a medication list: grounding checks, duration ownership,
    and the usual-dose check (src/guardrails/dose_range.py)."""
    from src.guardrails.dose_range import dose_range_flags
    return (check_medications(medications, transcript) + duration_flags(medications, transcript)
            + dose_range_flags(medications))
