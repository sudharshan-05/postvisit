"""
PostVisit AI - evaluation metrics used by scripts/step_d_metrics.py.

Definitions (stated in every report so the numbers can be read correctly):

- normalize(): Unicode NFC, lower case, punctuation and symbols removed
  (Unicode categories P* and S*), whitespace collapsed. Combining marks (M*),
  which Tamil vowel signs use, are kept.
- WER: word-level Levenshtein distance / number of reference words, after
  normalize(). Words are whitespace-split, so agglutinative Tamil words count
  as single long words.
- CER: character-level Levenshtein distance / number of reference characters,
  after normalize() with all spaces removed, so word segmentation is not
  penalised.
- Medication precision/recall: an extracted medication matches a gold one when
  their normalised names are equal or one contains the other. Each gold item
  matches at most once.
- Strength accuracy: share of matched medications whose strength (number plus
  unit, e.g. "650 mg") equals the gold strength after normalisation.
- Unsupported medication ("hallucination"): an extracted medication with at
  least one flag from the product's own guard,
  src/guardrails/grounding_guardrail.py: its supporting sentence is missing or
  not in the transcript, its name is not said in that sentence (cross-script
  consonant-skeleton match), or its strength number is not said in it. These
  are the same flags that block doctor sign-off.
"""

import re
import unicodedata
from typing import Any, Dict, List, Optional, Sequence



def normalize(text: Optional[str]) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text).lower()
    text = "".join(" " if unicodedata.category(c)[0] in ("P", "S") else c for c in text)
    return re.sub(r"\s+", " ", text).strip()


def _levenshtein(ref: Sequence, hyp: Sequence) -> int:
    prev = list(range(len(hyp) + 1))
    for i in range(1, len(ref) + 1):
        cur = [i] + [0] * len(hyp)
        for j in range(1, len(hyp) + 1):
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    return prev[-1]


def wer(reference: str, hypothesis: str) -> Optional[float]:
    ref, hyp = normalize(reference).split(), normalize(hypothesis).split()
    if not ref:
        return None
    return round(_levenshtein(ref, hyp) / len(ref), 4)


def cer(reference: str, hypothesis: str) -> Optional[float]:
    ref = normalize(reference).replace(" ", "")
    hyp = normalize(hypothesis).replace(" ", "")
    if not ref:
        return None
    return round(_levenshtein(list(ref), list(hyp)) / len(ref), 4)


def _norm_strength(s: Optional[str]) -> str:
    s = normalize(s)
    s = re.sub(r"\bmilligrams?\b", "mg", s)
    s = re.sub(r"\bmicrograms?\b", "mcg", s)
    return s.replace(" ", "")


def _name_match(a: str, b: str) -> bool:
    a, b = normalize(a), normalize(b)
    return bool(a and b) and (a == b or a in b or b in a)


def medication_scores(predicted: List[Dict[str, Any]], gold: List[Dict[str, Any]]) -> Dict[str, Any]:
    pred = [p for p in predicted or [] if p.get("name")]
    unmatched_gold = list(range(len(gold)))
    matches = []
    false_pos = []
    for p in pred:
        hit = next((g for g in unmatched_gold if _name_match(p["name"], gold[g]["name"])), None)
        if hit is None:
            false_pos.append(p["name"])
        else:
            unmatched_gold.remove(hit)
            matches.append((p, gold[hit]))
    tp = len(matches)
    strength_ok = sum(1 for p, g in matches
                      if g.get("strength") and _norm_strength(p.get("strength")) == _norm_strength(g["strength"]))
    strength_total = sum(1 for _, g in matches if g.get("strength"))
    return {
        "true_positives": tp,
        "predicted": len(pred),
        "gold": len(gold),
        "precision": round(tp / len(pred), 4) if pred else None,
        "recall": round(tp / len(gold), 4) if gold else None,
        "strength_correct": strength_ok,
        "strength_total": strength_total,
        "strength_accuracy": round(strength_ok / strength_total, 4) if strength_total else None,
        "false_positive_names": false_pos,
        "missed_names": [gold[g]["name"] for g in unmatched_gold],
    }


def unsupported_medications(predicted: List[Dict[str, Any]], transcript: str) -> List[Dict[str, Any]]:
    """One entry per medication with at least one grounding flag."""
    from src.guardrails.grounding_guardrail import check_medications

    by_index: Dict[int, List[str]] = {}
    for f in check_medications(predicted or [], transcript):
        by_index.setdefault(f["medication_index"], []).append(f["reason"])
    return [{"name": (predicted[i] or {}).get("name"), "reasons": reasons} for i, reasons in sorted(by_index.items())]


def percentile(values: List[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile (same as numpy's default)."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * q / 100
    lo, hi = int(k), min(int(k) + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (k - lo), 3)
