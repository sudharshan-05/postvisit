# Understanding improvements (23 Dec 2026)

What was wrong, what the research suggests, what was changed, and what it measurably did.

## How it was measured

The repo owner recorded one Tamil and one English consultation from a fictional two-person script
(about 50 s each). The script is the reference. Results from these recordings stay in
`reports/private/` (git-ignored); only the numbers are here.

Each change was compared on the **same stored transcripts with the same model** (Groq
`qwen/qwen3.8-27b`), so differences come from the change, not from speech recognition. The
synthetic English and Tamil clips used in Step C were rerun as regression checks. A final
end-to-end run used the full pipeline on both recordings.

## Problems found (against the script)

| Problem | Where it comes from |
|---|---|
| Amlodipine misheard ("Ambertai" in Tamil; a garbled phrase in English) | Speech recognition |
| English: the misheard Amlodipine dose vanished from the record with no warning | Extraction (LLM) |
| "30 days", said for Amlodipine only, was also given to Metformin (every run) | Extraction (LLM) |
| Tamil "after dinner" / "before breakfast" became "after food" / "before food" | Extraction (LLM), and a validator pattern |
| English "Reduce salt" heard as "Let your salt" was copied into the advice | Extraction (LLM) |
| Speaker labels right for only 48–61% of words | Speaker separation |

## Research and decisions

| Source | Finding | Decision |
|---|---|---|
| Kondrak and Dorr, *Automatic identification of confusable drug names* (AI in Medicine 2006); the basis of the FDA's name-confusion tool | Feature-based phonetic similarity (ALINE) finds sound-alike drug names that spelling misses | Added a weighted phonetic measure as a fallback for name suggestions. **Not** used to guess "Ambertai": it is as close to Ampicillin (0.59) as to Amlodipine (0.60), and offering sound-alike pairs side by side is a known medication-error risk |
| Whisper contextual biasing ([arXiv 2502.11572](https://arxiv.org/abs/2502.11572); [arXiv 2608.05759](https://arxiv.org/pdf/2608.05759)) | Prompt lists help rare words, but distractor words cause insertions of words never said | Tested a short medical-terms prompt (no drug names): same WER on both English clips, one more "HbA1c" right. **Not adopted** (no measurable gain). Drug names stay out of the prompt, because an inserted drug name would also pass the transcript grounding check |
| DiarizationLM ([arXiv 2401.03506](https://arxiv.org/abs/2401.03506)) | An LLM can correct speaker labels from content (25–31% fewer word diarization errors) | The extraction prompt no longer treats labels as authoritative: it judges who spoke from what is said. Correcting the transcript's labels is a next step |
| n2c2 2018 track 2 medication extraction ([JMIR Med Inform 2021](https://medinform.jmir.org/2021/5/e24678)) | Rule-based linking of attributes to the nearest drug mention beats learned models for most relations | Added a rule-based check for duration ownership, and one for doses whose name was lost |

## What was changed

1. **Name box at sign-off** (`RecordSignOff.tsx`). The doctor can type the correct name for any
   medication ("Ambertai" → Amlodipine). The server re-checks it: a typo comes back with "Use Amlodipine".
2. **Doses that lost their name are kept** (`src/guardrails/dose_coverage.py`). A strength said with a
   schedule but with no extracted medicine before it is added with no name; sign-off is blocked until
   the doctor names it or removes it.
3. **Duration ownership flag** (same module). A duration said once but given to a medicine other
   than the one said just before it gets a "duration" flag.
4. **Extraction prompt** (`src/medical_extractor.py`): judge speakers by content; a duration said in
   its own sentence belongs only to the medicine before it; keep the named meal; a dose with no
   recognisable name is kept with name null; garbled advice is restated and marked uncertain. None of
   the prompt's examples come from the test script.
5. **Validator** (`src/medical_validator.py`): Tamil "இரவு உணவுக்குப் பிறகு" now normalises to
   "after dinner", not "after food".
6. **Phonetic fallback for name suggestions** (`src/guardrails/drug_lexicon.py`).
7. **Production bug found in the final run, fixed** (`src/medical_validator.py`). Groq's free daily
   quota (100 requests) ran out; the NVIDIA fallback answered and returned `uncertain_items` as objects
   instead of text. The strict schema check then failed the whole consultation before the doctor saw it.
   List items of any shape are now turned into plain text, and the prompt states the shape
   (`tests/test_llm_output_shapes.py`).
8. **A medicine with no name cannot be signed off** (`api/services/consultation_service.py`). The
   final run showed an unnamed dose, confirmed at sign-off, crashing the patient's visit page. The
   doctor must now type the name or remove it; patient pages also show "Medicine name not recorded -
   ask your doctor" instead of failing for any older record.

## Results

Same transcripts, same model; old prompt (1 run) vs new (Tamil 2 runs, English 1 run).

| Measure | Before | After |
|---|---|---|
| Medication errors reaching sign-off **with no warning** (both recordings) | 5 | **0** |
| Medicine details right (name, strength, how often, when, how long; 15 per recording) | Tamil 12, English 9 | Tamil 12, English 9 |
| Other instructions right (6 per recording) | Tamil 6, English 4 | Tamil 6, English 5 |
| Synthetic regression clips | — | identical results |
| Name suggestions on 30 typical misspellings | 29 right, 0 wrong | 30 right, 0 wrong |

Medicine details did not change in total. The errors moved: the Tamil meal timings became right,
and the garbled Tamil Paracetamol strength ("650" came out garbled) was guessed as 500 mg in 3 of 4
new-prompt runs against 650 in the old runs. That guess is always flagged for the doctor. The
English Amlodipine dose is now in the record, unnamed and flagged, but its fields score zero
until the doctor completes them.

### Final end-to-end runs (full pipeline, final code)

Both recordings: PASS, no failed calls, patient pages HTTP 200. Groq's daily quota was used up by
then, so extraction and summaries came from the NVIDIA fallback (`qwen/qwen4-35b-a3b`).

- English: the lost Amlodipine dose was kept unnamed and blocked sign-off; Metformin's "30 days" was
  flagged; advice, follow-up and warning signs all right.
- Tamil: the fallback model wrote **"Omeprazole"** for the misheard Amlodipine, a different real drug.
  The checks caught it ("no supporting sentence"), and the dose detector also showed the 5 mg dose
  as having no heard name, so sign-off was blocked. (The test script confirms every flag
  automatically, so in the test it reached the patient; a doctor would have to decide.) This shows
  the fallback model breaks the "never guess a name" rule that the primary model follows.

## Not fixed, and next steps

1. **Let the doctor edit strength, frequency, timing and duration at sign-off.** Flags now point at
   every wrong value, but the doctor can only confirm or remove, not correct, anything except the
   name. This is the most useful next change.
2. **Speaker labels**: correct the transcript's labels with an LLM pass (DiarizationLM approach) or a
   better speaker-separation model; judge by the 48–61% word accuracy measured here.
3. **Amlodipine in speech**: a second, targeted listen to a flagged dose with a short drug list, used
   only as a suggestion (never written into the transcript), so insertions cannot pass the grounding check.
4. **Tamil speech model**: unchanged (25% of words wrong when English words are written in Tamil
   letters). Options: a Tamil medical language model for decoding, or fine-tuning on consented recordings.
5. **LLM capacity**: Groq's free tier allows 100 requests a day; one day of testing used it up. The
   NVIDIA fallback then carries every consultation and guesses drug names. A paid primary tier, or a
   stronger fallback model, is needed before real use.
6. **More reference recordings**: two recordings are too few to rank prompt changes reliably.
