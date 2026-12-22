"""English ASR runs once per recording; words are mapped back to speaker turns."""
import unittest

from src.asr_english import assign_words_to_turns

TURNS = [{"start_sec": 0.0, "end_sec": 2.0}, {"start_sec": 2.5, "end_sec": 6.0}]


def w(start, end, word):
    return {"start": start, "end": end, "word": word}


class AssignWordsToTurnsTests(unittest.TestCase):
    def test_words_go_to_the_turn_holding_their_midpoint(self):
        words = [w(0.1, 0.5, "Any"), w(0.6, 1.0, "fever?"), w(2.6, 3.0, "Yes,"), w(3.1, 3.5, "doctor.")]
        self.assertEqual(assign_words_to_turns(words, TURNS), ["Any fever?", "Yes, doctor."])

    def test_word_outside_every_turn_is_kept(self):
        # Falls in the gap between turns (VAD missed it): goes to the nearest turn, not dropped.
        self.assertEqual(assign_words_to_turns([w(2.05, 2.2, "paracetamol")], TURNS), ["paracetamol", ""])
        self.assertEqual(assign_words_to_turns([w(8.0, 8.4, "tomorrow")], TURNS), ["", "tomorrow"])

    def test_no_turns(self):
        self.assertEqual(assign_words_to_turns([w(0, 1, "hi")], []), [])


if __name__ == "__main__":
    unittest.main()
