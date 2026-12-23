"""
PostVisit AI - Medication grounding guardrail.

Checks every extracted medication against the transcript the extractor was given.
A medication is flagged when any of these fails:

1. evidence   - its source_text exists and at least 80% of its words are in the transcript;
2. name       - the drug name sounds like a word (or 2-3 adjacent words) of that evidence;
3. strength   - the number in its strength (e.g. 650 in "650 mg") is said in the evidence,
                as digits, English number words or Tamil number words;
4. spelling   - the name is on the medicine list (src/guardrails/drug_lexicon.py).
                Otherwise it is flagged, with "suggestions" when it clearly sounds
                like a listed medicine ("KeteriZen", "Keterize" -> Cetirizine).
                A medication with no name at all is flagged here too.

Tamil-script speech is transliterated to Latin and both sides are reduced to a
consonant skeleton (paracetamol and பேராசிட்டமால் both give "prstml"), so English
drug names said in Tamil can be matched.

The checks are deliberately strict. A flag does not remove anything: it blocks
doctor sign-off until the doctor removes the medication or confirms it (research
on AI scribes: Biro et al., JMIR 2025; pharmacovigilance drug-name guardrails,
arXiv 2407.18322). A false flag costs the doctor one click; a missed invented
drug can reach the patient.
"""

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Set

from src.guardrails.drug_lexicon import suggest

EVIDENCE_TOKEN_THRESHOLD = 0.8
NAME_SIMILARITY_THRESHOLD = 0.75

# ---------------------------------------------------------------- transliteration
_VOWELS = {"அ": "a", "ஆ": "aa", "இ": "i", "ஈ": "ii", "உ": "u", "ஊ": "uu", "எ": "e", "ஏ": "ee",
           "ஐ": "ai", "ஒ": "o", "ஓ": "oo", "ஔ": "au"}
_CONSONANTS = {"க": "k", "ங": "ng", "ச": "s", "ஞ": "nj", "ட": "t", "ண": "n", "த": "th", "ந": "n",
               "ப": "p", "ம": "m", "ய": "y", "ர": "r", "ல": "l", "வ": "v", "ழ": "zh", "ள": "l",
               "ற": "r", "ன": "n", "ஜ": "j", "ஷ": "sh", "ஸ": "s", "ஹ": "h", "ஶ": "sh"}
_SIGNS = {"ா": "aa", "ி": "i", "ீ": "ii", "ு": "u", "ூ": "uu", "ெ": "e", "ே": "ee", "ை": "ai",
          "ொ": "o", "ோ": "oo", "ௌ": "au"}
_VIRAMA = "்"
_AYTHAM = "ஃ"  # ஃப is how Tamil writes English "f"


def transliterate(text: str) -> str:
    """Coarse Tamil-script to Latin transliteration; Latin text passes through."""
    text = unicodedata.normalize("NFC", text or "")
    out: List[str] = []
    i = 0
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if ch == _AYTHAM and nxt == "ப":
            out.append("f")
            i += 2
            if i < len(text) and text[i] == _VIRAMA:
                i += 1
            elif i < len(text) and text[i] in _SIGNS:
                out.append(_SIGNS[text[i]])
                i += 1
            else:
                out.append("a")
            continue
        if ch in _CONSONANTS:
            out.append(_CONSONANTS[ch])
            if nxt == _VIRAMA:
                i += 2
                continue
            if nxt in _SIGNS:
                out.append(_SIGNS[nxt])
                i += 2
                continue
            out.append("a")
            i += 1
            continue
        if ch in _VOWELS:
            out.append(_VOWELS[ch])
        elif ch in _SIGNS or ch in (_VIRAMA, _AYTHAM):
            pass
        else:
            out.append(ch)
        i += 1
    return "".join(out).lower()


def skeleton(word: str) -> str:
    """Consonant skeleton used to compare drug names across scripts and accents."""
    w = transliterate(word)
    w = re.sub(r"[^a-z]", "", w)
    if not w:
        return ""
    w = re.sub(r"c(?=[eiy])", "s", w)
    w = w.replace("ph", "f").replace("th", "t").replace("sh", "s").replace("zh", "l")
    w = w.replace("ck", "k").replace("x", "ks").replace("q", "k")
    w = w.translate(str.maketrans({"c": "k", "b": "p", "d": "t", "g": "k", "z": "s", "v": "w", "j": "s"}))
    w = re.sub(r"[aeiouyh]", "", w)  # keep w (from v): "five" -> "fw"
    return re.sub(r"(.)\1+", r"\1", w)


# ---------------------------------------------------------------- numbers
_EN_NUMBERS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000, "half": 0.5,
}
_TA_NUMBERS = {
    "ஒன்று": 1, "ஒரு": 1, "இரண்டு": 2, "ரெண்டு": 2, "மூன்று": 3, "மூணு": 3, "நான்கு": 4, "நாலு": 4,
    "ஐந்து": 5, "அஞ்சு": 5, "ஆறு": 6, "ஏழு": 7, "எட்டு": 8, "ஒன்பது": 9, "பத்து": 10, "இருபது": 20,
    "முப்பது": 30, "நாற்பது": 40, "ஐம்பது": 50, "நூறு": 100, "இருநூறு": 200, "முந்நூறு": 300,
    "நானூறு": 400, "ஐநூறு": 500, "அறுநூறு": 600, "ஆயிரம்": 1000, "அரை": 0.5,
}
_EN_SKELETONS = {}
for _w, _v in _EN_NUMBERS.items():
    _EN_SKELETONS.setdefault(skeleton(_w), _v)


def _word_value(token: str) -> Optional[float]:
    if re.fullmatch(r"\d+(\.\d+)?", token):
        return float(token)
    for ta, v in _TA_NUMBERS.items():
        if token.startswith(ta):
            return v
    low = token.lower()
    if low in _EN_NUMBERS:
        return _EN_NUMBERS[low]
    sk = skeleton(token)
    # Tamil-script English number words ("சிக்ஸ்" = six) only by exact skeleton,
    # and only for skeletons long enough not to collide with ordinary words.
    if len(sk) >= 2 and sk in _EN_SKELETONS:
        return _EN_SKELETONS[sk]
    return None


def numbers_in(text: str) -> Set[float]:
    """All numbers said in text: digits, and runs of number words combined."""
    text = unicodedata.normalize("NFC", text or "")
    found: Set[float] = {float(m) for m in re.findall(r"\d+(?:\.\d+)?", text)}
    tokens = re.findall(r"[\w\u0B80-\u0BFF]+", text)
    run: List[float] = []

    def flush():
        if not run:
            return
        found.update(run)
        total, current = 0.0, 0.0
        for v in run:
            if v in (100, 1000):
                current = (current or 1) * v
                total += current
                current = 0.0
            else:
                current += v
        found.add(total + current)
        # colloquial "six fifty" = 650, "two fifty" = 250
        for a, b in zip(run, run[1:]):
            if 1 <= a <= 9 and 10 <= b <= 99:
                found.add(a * 100 + b)
        run.clear()

    for tok in tokens:
        if tok.lower() == "and" and run:
            continue
        v = _word_value(tok)
        if v is None:
            flush()
        else:
            run.append(v)
    flush()
    return found


def _strength_number(strength: Optional[str]) -> Optional[float]:
    m = re.search(r"\d+(?:\.\d+)?", strength or "")
    return float(m.group()) if m else None


# ---------------------------------------------------------------- checks
def _tokens(text: str) -> List[str]:
    text = unicodedata.normalize("NFC", text or "").lower()
    text = "".join(" " if unicodedata.category(c)[0] in ("P", "S") else c for c in text)
    return text.split()


def name_in_evidence(name: str, evidence: str) -> bool:
    words = _tokens(evidence)
    target = skeleton(name.split("(")[0])
    if not target:
        return True
    for n in (1, 2, 3):
        for i in range(len(words) - n + 1):
            cand = skeleton("".join(words[i:i + n]))
            if cand and SequenceMatcher(None, target, cand).ratio() >= NAME_SIMILARITY_THRESHOLD:
                return True
    return False


def check_medications(medications: List[Dict[str, Any]], transcript: str) -> List[Dict[str, Any]]:
    """Returns one flag per failed check; an empty list means every medication is grounded."""
    transcript_tokens = set(_tokens(transcript))
    flags: List[Dict[str, Any]] = []
    for idx, med in enumerate(medications or []):
        name = (med.get("name") or "").strip()
        evidence = med.get("source_text") or ""
        label = name or f"medication #{idx + 1}"

        # Name-based id, so removing another medication does not renumber this flag.
        key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or f"unnamed-{idx + 1}"

        def flag(check: str, reason: str, **extra):
            flags.append({"id": f"{key}:{check}", "medication_index": idx, "medication_name": name or None,
                          "check": check, "reason": reason, **extra})

        suggestions = suggest(name) if name else None
        if not name:
            # A dose with no name heard ("I am going to open 500 mg every morning"):
            # kept so it is not lost, but it cannot reach the patient unnamed by accident.
            flag("spelling", "No medicine name was heard for this dose. Type the medicine's name, or remove it; "
                             "it cannot be signed off without a name.", suggestions=[])
        elif suggestions:
            flag("spelling", f"'{name}' is not a known medicine name. Did you mean {' or '.join(suggestions)}? "
                             "Speech recognition may have misheard it.", suggestions=suggestions)
        elif suggestions == []:
            flag("spelling", f"'{name}' is not in PostVisit's medicine list. Check the spelling against the "
                             "recording; it may be misheard, or a medicine the list does not have.",
                 suggestions=[])

        ev_tokens = _tokens(evidence)
        if not ev_tokens:
            flag("evidence", f"{label}: no supporting sentence from the transcript.")
            continue
        share = sum(t in transcript_tokens for t in ev_tokens) / len(ev_tokens)
        if share < EVIDENCE_TOKEN_THRESHOLD:
            flag("evidence", f"{label}: supporting sentence not found in the transcript ({share:.0%} of words).")
            continue
        if name and not name_in_evidence(name, evidence):
            flag("name", f"'{name}' is not said in its supporting sentence. The name may be misheard or invented.")
        num = _strength_number(med.get("strength"))
        if num is not None and num not in numbers_in(evidence):
            flag("strength", f"{label}: strength '{med.get('strength')}' is not said in its supporting sentence.",
                 value=med.get("strength"))
    return flags
