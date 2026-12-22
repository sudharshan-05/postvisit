"""Unit tests for src/metrics.py (Step D evaluation metrics)."""

from src.metrics import (cer, medication_scores, normalize, percentile,
                         unsupported_medications, wer)


def test_normalize_keeps_tamil_vowel_signs_and_drops_punctuation():
    assert normalize("இரவு, சாப்பிட்ட!  பிறகு.") == "இரவு சாப்பிட்ட பிறகு"


def test_wer_and_cer_exact_and_errors():
    assert wer("take one tablet", "Take one tablet.") == 0.0
    assert wer("take one tablet", "take tablet") == round(1 / 3, 4)
    assert cer("abcd", "abxd") == 0.25
    # CER ignores word segmentation, WER does not
    assert cer("ab cd", "abcd") == 0.0
    assert wer("ab cd", "abcd") == 1.0
    assert wer("", "x") is None


def test_medication_scores_precision_recall_strength():
    gold = [{"name": "paracetamol", "strength": "650 mg"},
            {"name": "cetirizine", "strength": "10 mg"}]
    pred = [{"name": "Paracetamol", "strength": "650 milligrams"},
            {"name": "Ibuprofen", "strength": "400 mg"}]
    s = medication_scores(pred, gold)
    assert s["precision"] == 0.5 and s["recall"] == 0.5
    assert s["strength_accuracy"] == 1.0
    assert s["false_positive_names"] == ["Ibuprofen"]
    assert s["missed_names"] == ["cetirizine"]


def test_unsupported_medications_checks_evidence_in_transcript():
    transcript = "take paracetamol 650 mg after food"
    pred = [{"name": "Paracetamol", "source_text": "paracetamol 650 mg after food"},
            {"name": "Metformin", "source_text": "metformin 500 mg at night"},
            {"name": "Vitamin D", "source_text": None}]
    names = [u["name"] for u in unsupported_medications(pred, transcript)]
    assert names == ["Metformin", "Vitamin D"]


def test_percentile_linear():
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile([10], 95) == 10
    assert percentile([], 50) is None
