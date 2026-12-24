# Latency: how long the doctor waits for a record

## The problem

Speech recognition is where the time goes. For a 2-minute English recording, the
rest of the pipeline (decoding, speaker separation, checks, LLM extraction) takes a
few seconds; Whisper on the CPU took the rest. The work also started only after the
whole recording had been uploaded, so the doctor waited for all of it after the visit.

Measured parts of the speech step (125 s clip): speaker separation 0.12 s in total,
audio load 0.02 s, Whisper model load 5–13 s, Whisper transcription 33–104 s.

## What changed

| Change | Where | Why |
|---|---|---|
| **Live transcription.** The browser sends the recording in 5 s pieces during the visit; the worker transcribes each new stretch of about 20 s, cut at the quietest moment so no word is split. At Stop, the job reuses those words and transcribes only the rest. | [src/live_transcription.py](../src/live_transcription.py), `/api/v1/consultations/live/*` in [api/routes/consultations.py](../api/routes/consultations.py), [AudioRecorder.tsx](../postvisit-frontend/components/clinical/AudioRecorder.tsx) | The work happens while the doctor talks, not after. |
| **Batched Whisper** (`BatchedInferencePipeline`, batch 8). It cuts the audio at silences (Silero VAD), so silence is skipped, and decodes the pieces together. | [src/asr_english.py](../src/asr_english.py) | 44.5 s → 32.6 s on its own. |
| **6 CPU threads instead of 12** (half the logical CPUs). | same | The i5-13420H has 4 performance cores, 4 efficiency cores and 12 threads; using all 12 made Whisper slower and erratic (51.6 s, then 103.7 s for the same clip). |
| **Greedy decoding** (beam 1). | same | Same errors as beam 5 here, about 3 s faster batched. |
| **Models loaded at worker start** (Whisper and IndicConformer, `PRELOAD_MODELS=en,ta`), with one warm-up call. | [src/workflow/model_warmup.py](../src/workflow/model_warmup.py) | The first consultation no longer pays the load. `/health` shows `worker.models`. |
| **Progress and notification.** The worker writes the share transcribed every 2 s; the list shows "Transcribing 42%". A notifier in the doctor pages shows a toast with an Open button, plus a desktop notification when allowed, as soon as a record is ready, needs review or failed. | [orchestrator.py](../src/workflow/orchestrator.py) `_progress_reporter`, [ProcessingProgress.tsx](../postvisit-frontend/components/clinical/ProcessingProgress.tsx), [ReadyNotifier.tsx](../postvisit-frontend/components/layout/ReadyNotifier.tsx) | The doctor is told; no manual refresh. |

## Results

The clip is the synthetic English consultation from `fixtures/synthetic`, repeated to
125 s. Hardware: Intel Core i5-13420H laptop (8 cores, 12 threads), 15.7 GB RAM,
Windows 11, no GPU. Records were kept in memory, and the LLM was Groq.

Files: [reports/latency/before.json](../reports/latency/before.json) and [reports/latency/after.json](../reports/latency/after.json).

| Measure | Before (commit 3352084) | After |
|---|---|---|
| Whisper alone, 125 s clip | 103.7 s (0.83 s per audio second) | 35.7 s (0.29 s per audio second) |
| Upload → record ready for review | 97.7 s (model loaded by this upload) | 43.1 s (model already loaded) |
| **Live recording: Stop → record ready** | 97.7 s (there was no live mode: upload after the visit) | **11.6 s** |
| Recording already transcribed when Stop was pressed | 0 s | 105 of 125 s |
| Word error rate, upload | 7.2% | 9.75% |
| Word error rate, live | (none) | 6.8% |
| Model load at the first consultation | 12.7 s | 0 (done at start: 18–19 s for Whisper, 20 s for IndicConformer, in the background) |

During the live run the transcript ran about 15–30 s behind the speaker. The
recording's speed was real time: 25 pieces, one every 5 s.

Word error rate: every word the new settings get wrong and the old ones do not is a
number or unit written another way ("3" / "three", "mg" / "milligrams"). The one
error that changes meaning, "cetirizine" heard as "keterizen", happens in every setting,
old and new, and the sign-off spelling check offers cetirizine for it. The metric does
not normalise numbers, so it counts these as errors.

The live run scores better than the upload because it decodes 20–28 s windows one at a time.

## Not measured, and limits

- **Tamil**: live preview only. IndicConformer gives no word times, so the job transcribes a
  Tamil recording again, turn by turn, after Stop (as before). The live view still shows
  the transcript during the visit.
- **The doctor's real recordings and microphone audio in a browser**: the live run sent a
  webm/opus file made with ffmpeg, in pieces, the way the browser does. It was not recorded
  through a real browser and microphone.
- **One recording at a time.** If two doctors record at once, the live windows share the CPU.
  On its own, each window finished well within the time it took to speak: 6.3–8.8 s for windows of 14–21 s.
- **Split mode (separate worker container)**: the live files sit in the shared upload volume,
  so this works the same way, but it has not been run (Supabase migrations 007 and 008 are
  not applied yet; see docs/reliability.md).

## Settings

`WHISPER_BEAM_SIZE` (1), `WHISPER_BATCH_SIZE` (8; 1 = one window at a time),
`WHISPER_CPU_THREADS` (half the logical CPUs), `WHISPER_VAD` (on, used by the
one-window decoder only), `PRELOAD_MODELS` (`en,ta`; `off`), `LIVE_TRANSCRIPTION` (on),
`LIVE_WINDOW_SECONDS` (20), `LIVE_MAX_WINDOW_SECONDS` (28), `LIVE_SESSION_IDLE_HOURS` (3).

## Run it again

```
python scripts/latency/measure_latency.py --label after --scenarios asr,upload,live --preload en,ta --wait-models
git worktree add ../postvisit_before <old commit>
python scripts/latency/measure_latency.py --label before --scenarios upload --code-root ../postvisit_before
```
