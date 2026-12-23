"""
Transcript irregularity checks (input guardrail for the language model).

Run right after speech recognition, before extraction. The existing transcript
guardrail stops a workflow only when there is nothing to work with (empty or
two-word transcripts, broken timestamps). These checks look for signs that the
transcript is unreliable in a way the doctor should know about before trusting
the record built from it. None of them stops the workflow: each finding is
stored with the record and shown at sign-off.

Severity:
  warning - the doctor must acknowledge it at sign-off ("I checked the recording").
  info    - shown, no action needed.

Checks (thresholds set from the stored test transcripts, where normal speech
runs up to about 6 words a second and the longest pause is 3 seconds):
  repeated_phrase  - a phrase repeated 3+ times in a row: speech models loop on
                     noise and silence ("thank you thank you thank you ...").
  speech_rate      - more than 8 words a second over a turn of 10+ words: more
                     text than anyone can say, usually invented by the model.
  silence_gap      - 20+ seconds between two turns: speech there may be lost.
  low_coverage     - turns cover less than 40% of a recording longer than 30 s.
  language_mismatch- an English consultation mostly in Tamil script, or a Tamil
                     consultation with no Tamil script: the wrong language was
                     probably chosen at upload, and the transcript is unreliable.
  dose_without_unit- a number said with a schedule word but no unit ("take 500
                     every morning"): the extraction has to guess mg/ml/tablets.
  one_speaker      - every turn has the same speaker label; who said what may
                     be wrong (information only).
"""

import re
from typing import Any, Dict, List, Optional

REPEAT_MIN_TIMES = 3
REPEAT_MAX_PHRASE_WORDS = 8
MAX_WORDS_PER_SECOND = 8.0
RATE_MIN_WORDS = 10
SILENCE_GAP_SECONDS = 20.0
MIN_COVERAGE = 0.4
COVERAGE_MIN_AUDIO_SECONDS = 30.0
LANGUAGE_MIN_LETTERS = 40

_TAMIL = re.compile(r"[\u0B80-\u0BFF]")
_LATIN = re.compile(r"[A-Za-z]")
_WORD = re.compile(r"[\w\u0B80-\u0BFF']+", re.UNICODE)
_SCHEDULE = re.compile(
    r"\b(morning|night|bedtime|daily|once|twice|thrice|every|after|before|food|breakfast|lunch|dinner)\b|"
    r"(காலை|இரவு|மதியம்|தினமும்|சாப்பா|உணவு|முன்|பின்|பிறகு)", re.I)
_UNIT_AFTER = re.compile(
    r"^\s*(mg|milligrams?|mcg|micrograms?|g|gm|grams?|ml|units?|iu|tablets?|tabs?|capsules?|caps?|drops?|"
    r"puffs?|sachets?|spoons?|teaspoons?|%|percent|எம்ஜி|மில்லி|மாத்திரை|days?|weeks?|months?|years?|"
    r"times?|hours?|minutes?|litres?|liters?|kg|am|pm|o'?clock|நாள்|வார|மாத)", re.I)
_LAB_BEFORE = re.compile(r"(sugar|bp|pressure|hba1c|a1c|cholesterol|weight|age|temperature|fever|pulse|"
                         r"report|level|count|reading|test|number|room|token|phone)\W*$", re.I)


def _clock(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _issue(kind: str, severity: str, message: str, n: int, **extra) -> Dict[str, Any]:
    return {"id": f"transcript:{kind}:{n}", "kind": kind, "severity": severity, "message": message, **extra}


def _repeated_phrases(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for turn in turns:
        words = [w.lower() for w in _WORD.findall(str(turn.get("text", "")))]
        i, found = 0, None
        while i < len(words) and not found:
            for n in range(1, REPEAT_MAX_PHRASE_WORDS + 1):
                phrase = words[i:i + n]
                if len(phrase) < n:
                    break
                times = 1
                while words[i + times * n:i + (times + 1) * n] == phrase:
                    times += 1
                # A single word repeated needs more repeats ("no no no" is normal speech).
                needed = REPEAT_MIN_TIMES + (2 if n == 1 else 0)
                if times >= needed:
                    found = (" ".join(phrase), times)
                    break
            i += 1
        if found:
            out.append({"phrase": found[0], "times": found[1], "start": turn.get("start"), "end": turn.get("end")})
    return out


def _doses_without_unit(text: str) -> List[str]:
    out = []
    for m in re.finditer(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w.])", text):
        value = float(m.group(1))
        if value < 2 or value in (24, 365):
            continue
        after, before = text[m.end():m.end() + 25], text[max(0, m.start() - 25):m.start()]
        if _UNIT_AFTER.match(after) or _LAB_BEFORE.search(before):
            continue
        window = text[max(0, m.start() - 40):m.end() + 40]
        if _SCHEDULE.search(window) and re.search(r"\b(take|tablet|medicine|dose|எடுத்து|மாத்திரை|சாப்பிடு)", window, re.I):
            out.append(window.strip())
    return out


def check_transcript(turns: List[Dict[str, Any]], language: str = "en",
                     audio_seconds: Optional[float] = None) -> List[Dict[str, Any]]:
    """Irregularities in a speaker-labelled transcript, most serious first."""
    # The diarizer's turns use start_sec/end_sec; stored transcripts use start/end.
    turns = [{**t, "start": float(t.get("start", t.get("start_sec")) or 0.0),
              "end": float(t.get("end", t.get("end_sec")) or 0.0)}
             for t in (turns or []) if isinstance(t, dict) and str(t.get("text", "")).strip()]
    issues: List[Dict[str, Any]] = []
    if not turns:
        return issues
    n = 0

    for rep in _repeated_phrases(turns):
        n += 1
        issues.append(_issue("repeated_phrase", "warning",
                             f"\"{rep['phrase']}\" is repeated {rep['times']} times in a row at "
                             f"{_clock(rep['start'] or 0)}. Speech recognition sometimes loops like this on noise; "
                             "text around it may be invented or missing.", n,
                             start=rep["start"], end=rep["end"]))

    for t in turns:
        words = len(_WORD.findall(str(t["text"])))
        start, end = float(t.get("start") or 0), float(t.get("end") or 0)
        span = end - start
        if words >= RATE_MIN_WORDS and span > 0 and words / span > MAX_WORDS_PER_SECOND:
            n += 1
            issues.append(_issue("speech_rate", "warning",
                                 f"{words} words in {span:.1f} seconds at {_clock(start)}: more than anyone can say. "
                                 "Part of this text may be invented by speech recognition.", n, start=start, end=end))

    for a, b in zip(turns, turns[1:]):
        gap = float(b.get("start") or 0) - float(a.get("end") or 0)
        if gap >= SILENCE_GAP_SECONDS:
            n += 1
            issues.append(_issue("silence_gap", "warning",
                                 f"No speech was transcribed between {_clock(a['end'])} and {_clock(b['start'])} "
                                 f"({gap:.0f} seconds). If anything was said there, it is missing from the record.",
                                 n, start=a.get("end"), end=b.get("start")))

    if audio_seconds and audio_seconds >= COVERAGE_MIN_AUDIO_SECONDS:
        covered = sum(max(0.0, float(t.get("end") or 0) - float(t.get("start") or 0)) for t in turns)
        if covered / audio_seconds < MIN_COVERAGE:
            n += 1
            issues.append(_issue("low_coverage", "warning",
                                 f"Speech was transcribed for only {covered:.0f} of {audio_seconds:.0f} seconds "
                                 f"({covered / audio_seconds:.0%}). Parts of the consultation may be missing.", n))

    text = " ".join(str(t["text"]) for t in turns)
    tamil, latin = len(_TAMIL.findall(text)), len(_LATIN.findall(text))
    if tamil + latin >= LANGUAGE_MIN_LETTERS:
        lang = (language or "").lower()
        if lang.startswith("en") and tamil / (tamil + latin) > 0.5:
            n += 1
            issues.append(_issue("language_mismatch", "warning",
                                 "The consultation was uploaded as English, but most of the transcript is in Tamil "
                                 "script. The wrong language may have been chosen; the transcript may be unreliable.",
                                 n))
        elif lang.startswith("ta") and tamil == 0:
            n += 1
            issues.append(_issue("language_mismatch", "warning",
                                 "The consultation was uploaded as Tamil, but the transcript has no Tamil text. The "
                                 "wrong language may have been chosen; the transcript may be unreliable.", n))

    for window in _doses_without_unit(text)[:3]:
        n += 1
        issues.append(_issue("dose_without_unit", "warning",
                             f"A number is said with a schedule but no unit: \"{window}\". Check whether it is mg, ml "
                             "or a number of tablets.", n, excerpt=window))

    if len(turns) >= 4 and len({str(t.get("speaker")) for t in turns}) == 1:
        n += 1
        issues.append(_issue("one_speaker", "info",
                             "Every turn has the same speaker label, so who said what may be wrong. Check that "
                             "instructions in the record were given by the doctor.", n))

    order = {"warning": 0, "info": 1}
    return sorted(issues, key=lambda i: order.get(i["severity"], 2))


def unacknowledged(issues: List[Dict[str, Any]], acknowledged_ids) -> List[Dict[str, Any]]:
    """Warnings the doctor has not acknowledged yet (sign-off is refused while any remain)."""
    acknowledged = set(acknowledged_ids or [])
    return [i for i in issues or [] if i.get("severity") == "warning" and i.get("id") not in acknowledged]
