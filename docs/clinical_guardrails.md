# Clinical guardrails: transcript checks, usual-dose check, doctor corrections

What happens between speech recognition and the patient portal, and where the doctor decides.

```
audio -> speech recognition -> TRANSCRIPT CHECKS (input guardrail) -> LLM extraction
      -> grounding + duration + USUAL-DOSE CHECKS (output guardrail) -> doctor sign-off
      -> patient portal shows the signed-off version (with the doctor's corrections)
```

## 1. Transcript checks (`src/guardrails/transcript_checks.py`)

Run in the workflow right after speech recognition (and on the synchronous path). They never
stop the workflow; findings are stored with the record as `transcript_checks` and shown at the
top of the sign-off panel. A **warning** must be acknowledged ("I checked the recording")
before sign-off; **info** is shown only.

| Check | Finds | Severity |
|---|---|---|
| repeated_phrase | a phrase repeated 3+ times in a row (speech models loop on noise) | warning |
| speech_rate | more than 8 words a second over a turn of 10+ words (invented text) | warning |
| silence_gap | 20+ seconds between turns (speech may be lost) | warning |
| low_coverage | turns cover less than 40% of a recording longer than 30 s | warning |
| language_mismatch | English upload mostly in Tamil script, or Tamil upload with no Tamil text | warning |
| dose_without_unit | "take 500 every morning": a number with a schedule but no unit | warning |
| one_speaker | every turn has the same speaker label | info |

Thresholds come from the stored test transcripts (normal speech up to about 6 words a
second, pauses up to 3 seconds). On the two owner recordings and the synthetic clips, the
checks find nothing; they do flag the old English run that came out in Tamil script.

## 2. Usual-dose check (`src/guardrails/dose_range.py`)

Part of the sign-off flags (`medication_flags`), so it runs on the extracted record and
again on whatever the doctor sends (a medicine renamed at sign-off is checked too).

- Table of usual adult single doses for 242 common medicines (generic names, plus 41
  single-medicine Indian brands such as Dolo, Thyronorm, Amlong). Ranges are wide on purpose
  (extended-release tablets and common loading doses included): the target is a strength
  10, 100 or 1000 times off, the typical speech-recognition error ("five" heard as "five
  hundred"), not a prescribing rule.
- Above the range: flagged. Below it: flagged only when below a fifth of the minimum
  (small doses for children and older people are normal).
- The flag suggests the in-range value the number most likely was (500 mg Amlodipine ->
  "5 mg"; 50 mg Thyronorm -> "50 mcg").
- Methotrexate taken daily (usually weekly) gets a "frequency" flag.
- Skipped: combinations, strengths without a weight unit (tablets, units, IU, ml), and
  medicines not in the table.

The ranges were set from standard product information and should be reviewed by a
clinician before real use.

## 3. The doctor's answer reaches the patient (`RecordSignOff.tsx`, `review_consultation`)

- At sign-off the doctor can correct any field (name, strength, how often, when, how long),
  pick a suggested value ("Use 5 mg"), remove a medicine, or confirm a flag after checking
  the recording.
- A corrected field answers the flags about that field; the server checks the corrected
  record again, so a typed 500 mg Amlodipine is still flagged.
- Each correction is saved as `doctor_corrections` (field, from, to, corrected_by);
  acknowledged transcript warnings as `transcript_checks_acknowledged`.
- The patient portal (medications, visit summary, chat) reads the signed-off record, so it
  shows the corrected values.

## Measured on the owner's two recordings (full pipeline, 2026-12-24)

| | Tamil | English |
|---|---|---|
| Flags raised | misheard name, Paracetamol strength, Metformin duration | unnamed dose, Metformin duration; after naming: **Amlodipine 500 mg outside usual dose, suggestion 5 mg** |
| After the doctor's corrections, the patient sees | Metformin 500 mg after dinner; Amlodipine 5 mg before breakfast, 30 days; Paracetamol 650 mg as needed | Metformin 500 mg after dinner; Paracetamol 650 mg as needed; Amlodipine 5 mg |
| Before this change | Paracetamol 500 mg, Metformin "30 days" (confirm or remove only) | **Amlodipine 500 mg with no warning** |

(The test script plays the doctor: it applies the corrections given on its command line and
confirms everything else. A real doctor would also fill in Amlodipine's timing in English.)
