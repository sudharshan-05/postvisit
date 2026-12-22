# Step C: real end-to-end pipeline run

Date: 2026-12-22. Script: [scripts/step_c_pipeline_run.py](../scripts/step_c_pipeline_run.py).
Raw reports: [reports/step_c/](../reports/step_c/).

## What was run

One Tamil and one English recording, each through the full API chain:

upload → background worker (input check, audio decode and quality check,
diarization + ASR, transcript check, LLM extraction, validation, persist) →
doctor sign-off → patient summary (LLM) → summary approval → patient view.

| | Tamil | English |
|---|---|---|
| File | `test_two_speaker_tamil.wav` (34.45 s, 2 speakers) | `fixtures/synthetic/english_consult_01.wav` (62.48 s) |
| Provenance | Synthetic or consented (stated by repo owner). Not committed. | **Synthetic**: Windows offline TTS reading a script in the repo |

Nothing was mocked. The ASR is the local `ai4bharat/indic-conformer-600m-multilingual` model on CPU.
Extraction and summary used Groq with `LLM_MODEL=qwen/qwen3.8-27b` from `.env`.
`APP_ENV` was forced to `production`, so every call carried a real HS256 JWT signed with
`SUPABASE_JWT_SECRET`, for two synthetic identities (`DR-SYN-01` doctor, `PT-SYN-*` patients).

Hardware: Intel Core i5-13420H (8 cores), 15.7 GB RAM, Windows 11, CPU only, no GPU.

## Result

Both runs reach the patient view with an approved summary (`result: PASS` in both reports)
after the three fixes below. Records were kept **in memory** because the Supabase project in
`.env` no longer exists (see failure 1). The run is not yet proven against a live database.

### Timings (seconds, single run each, warm model)

| Stage | Tamil | English |
|---|---|---|
| Upload HTTP | 0.02 | 0.02 |
| PROCESSING_AUDIO (decode, resample, quality check) | 2.91 | 1.98 |
| TRANSCRIBING (diarization + ASR) | 23.18 | 29.21 |
| EXTRACTING_MEDICAL_DATA (LLM) | 2.21 | 2.53 |
| Other worker steps | < 0.01 | < 0.01 |
| Worker total (upload → pending review) | 29.87 | 35.90 |
| Doctor sign-off | 0.01 | 0.004 |
| Patient summary (LLM) | 14.58 | 28.99 |
| Summary approval | 0.01 | 0.01 |
| Patient view | 0.01 | 0.04 |
| End to end (script wall clock) | 44.51 | 64.97 |

One sample per language: these are not percentiles. Cold start is extra: on the first run
after a restart, loading the ASR model fetched 404 files from Hugging Face and took about
2 min 17 s before transcription began.

### Output quality (by inspection; measured numbers are in Step D)

- **Tamil:** transcript coherent, both speakers separated, roles labelled Patient/Doctor correctly.
  Extraction: Paracetamol 650 mg twice daily after food for 5 days, Metformin 500 mg once daily
  after dinner, Vitamin D capsule once weekly, follow-up in 1 week. This matches the transcript.
- **English:** the ASR model has no English. It outputs Tamil-script phonetic text
  (for example `டாக்டர் ஐ ஹவ ஹட அ பீவர் பார் த்ரீ ேஸ்` for "Doctor, I have had a fever for three days").
  The LLM still recovered Paracetamol 650 mg three times a day for 5 days correctly. It then
  **invented "Cefuroxime 250 mg twice daily for 5 days"**, an antibiotic, where the script says
  cetirizine 10 mg once at night. Because the test sign-off approves the record unchanged,
  this invented antibiotic reached the patient view.

## Failures found, in order

| # | Failure | Where | Status |
|---|---|---|---|
| 1 | Supabase host in `.env` does not resolve (NXDOMAIN); the project appears deleted. Upload returns HTTP 500 because the media upload is fatal, while other writes fall back to memory silently. The workflow repository still logs "Supabase connected". | `api/repositories/consultation_repository.py:157`, `api/repositories/workflow_repository.py` | **Open.** Needs a new Supabase project (Step E). Report: `reports/step_c/ta_synthetic_01_supabase_attempt.json` |
| 2 | Every real upload crashed in the worker: `AudioQualityGuardrail.validate` ran `np.all(np.isfinite(...))` on the `torch.Tensor` that `load_and_normalize_audio` returns, and raised `TypeError`. Tests never passed a tensor. | `src/guardrails/audio_guardrail.py:48` | **Fixed**: convert tensors to numpy. 2 tests added. |
| 3 | When the worker crashes, the consultation and workflow run stay `queued` / `processing_audio` forever. The exception is only logged. | `src/workflow/worker.py:91-95` | **Open** (Step G, worker crash recovery) |
| 4 | Every approved consultation returned HTTP 404 to the patient. The extractor stores `follow_up` as `{time, instructions}`, the patient response model expects a string, and the validation error is reported as `NOT_FOUND`. Tests seeded a hand-written record with a string. | `src/services/patient_service.py` (5 places), `api/routes/patient.py:147` | **Fixed**: one `_follow_up_text()` helper. Regression test added. The error-to-404 mapping is still open. |
| 5 | Per-stage timings were not available: the orchestrator never marks steps `running`, so `started_at` is always null, and the API response dropped `created_at`. | `src/workflow/orchestrator.py`, `api/schemas/workflow.py` | **Fixed** for measurement: `created_at` exposed on workflow steps. Steps are still never marked `running`. |
| 6 | **No authentication on `/api/v1/consultations/*`.** `GET /api/v1/consultations` with no token returns 200, and so do upload, read, transcript edit and doctor sign-off. The sign-off takes `doctor_name` from the request body, so anyone can sign off as any doctor. (Patient routes correctly return 401.) | `api/routes/consultations.py:38-41, 320-334` | **Open, high priority.** Not changed here. |
| 7 | No English ASR. The upload route accepts no language, the consultation path hard-codes `ta`, and IndicConformer does not support English. | `api/routes/consultations.py:78`, `api/services/consultation_service.py:82`, `api/services/pipeline_service.py:96` | **Open** |
| 8 | LLM invented a medication (Cefuroxime) from garbled ASR, and nothing in the review step flags medications whose evidence is not in the transcript. | extraction + review | **Open.** Measured in Step D |
| 9 | An uploaded consultation is never linked to a patient. The patient view only finds it through `medical_record.patient.patient_id`, which the run set in the doctor's amended record. | `api/services/consultation_service.py:77`, `src/services/patient_service.py:1479` | **Open** |
| 10 | The API requires doctor sign-off before a patient summary can be made. The plan's step order listed summary before sign-off; the script follows the API. | `src/services/summary_service.py` | By design. Plan wording only. |
| 11 | Local `.env` sets `APP_ENV=test`, which turns on header-based login. Fine for tests, dangerous if this file is ever used on a server. | `.env` (not committed) | **Open**: note for deployment |

## Still unproven

- Any run against a live Supabase database and storage.
- Real (non-TTS) English speech. With no English ASR this will fail the same way.
- Timing beyond one sample per language. Step D gives percentiles.
- Doctor review catching wrong extractions: the test sign-off approved without reading.

## Tests

- Before Step C: 284 passed, 1 skipped, 0 failed.
- After Step C: **278 passed, 14 failed, 1 skipped** (292 + 1; 4 new tests were added).
  All 14 failures are in `tests/test_extraction.py` and have the same cause: those tests call
  the live Groq API, and the account had hit its daily cap (HTTP 429, 100 requests a day for
  `qwen/qwen3.8-27b`) after the earlier suite run and the Step C runs. Step C does not change
  the extractor, the LLM client or the validator. They have not yet been re-run with quota
  available, so a green suite after Step C is **not yet shown**.
- New tests: torch-tensor input to the audio guardrail (2), and the extractor-shaped
  `follow_up` through the patient view (1). Each fails without its fix.

Two more findings from this:

| # | Failure | Where | Status |
|---|---|---|---|
| 12 | The unit suite calls the live LLM, so it uses up the daily quota and fails when the quota runs out. | `tests/test_extraction.py` | **Open**: mock the LLM in unit tests (Step G) |
| 13 | When the LLM call fails (here, HTTP 429), extraction silently switches to a rule-based fallback. The record does not say which path produced it, so a doctor cannot tell. | `src/medical_extractor.py:345-347` | **Open** |
