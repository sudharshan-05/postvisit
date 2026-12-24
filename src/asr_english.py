"""
PostVisit AI - English ASR (faster-whisper, open source, CPU int8).

IndicConformer, used for Tamil, has no English, so English consultations are
transcribed with Whisper large-v3-turbo through faster-whisper (MIT licence).

Settings (environment), with the defaults chosen by measurement on a 125 s English clip
on the clinic laptop (Intel i5-13420H, 8 cores / 12 threads; docs/latency.md):
  WHISPER_MODEL         default "large-v3-turbo"
  WHISPER_COMPUTE_TYPE  default "int8" (CPU)
  WHISPER_BEAM_SIZE     default 1 (greedy). Beam 5 was 51.6 s, greedy 51.0 s, same errors.
  WHISPER_BATCH_SIZE    default 8: BatchedInferencePipeline. It cuts the audio at silences
                        (Silero VAD, so silence is skipped) and decodes the pieces together.
                        0 or 1 = the one-window-at-a-time decoder.
  WHISPER_VAD           default on; used by the one-window-at-a-time decoder only (the
                        batched pipeline always cuts at silences).
  WHISPER_CPU_THREADS   default: half the logical CPUs (about the physical cores). All 12
                        threads took 44.5 s batched; 6 took 32.6 s: hyper-threads and the
                        slower efficiency cores contend instead of helping.

The prompt only sets the scene. It deliberately lists no drug names: biasing the
decoder toward a drug list could make it write a listed drug that was not said.
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_WHISPER_MODEL = "large-v3-turbo"
SCENE_PROMPT = "A doctor and a patient talking in a clinic in India."

_model = None
_pipeline = None
_lock = threading.Lock()


def _env_on(name: str, default: str = "on") -> bool:
    return os.getenv(name, default).strip().lower() not in ("0", "off", "false", "no")


def cpu_threads() -> int:
    configured = os.getenv("WHISPER_CPU_THREADS", "").strip()
    if configured:
        return max(1, int(configured))
    return max(2, (os.cpu_count() or 4) // 2)


def beam_size() -> int:
    return max(1, int(os.getenv("WHISPER_BEAM_SIZE", "1") or 1))


def batch_size() -> int:
    return max(0, int(os.getenv("WHISPER_BATCH_SIZE", "8") or 0))


def model_loaded() -> bool:
    return _model is not None


def get_whisper_model():
    """Loads the Whisper model once per process (thread-safe)."""
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel

            name = os.getenv("WHISPER_MODEL", DEFAULT_WHISPER_MODEL)
            compute = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
            threads = cpu_threads()
            logger.info(f"[ASR-EN] Loading faster-whisper model '{name}' ({compute}, CPU, {threads} threads)...")
            _model = WhisperModel(name, device="cpu", compute_type=compute, cpu_threads=threads)
            logger.info("[ASR-EN] Model loaded.")
        return _model


def _get_pipeline():
    global _pipeline
    model = get_whisper_model()
    with _lock:
        if _pipeline is None:
            from faster_whisper import BatchedInferencePipeline
            _pipeline = BatchedInferencePipeline(model)
        return _pipeline


def warm_up() -> float:
    """Loads the model and runs one second of audio through it, so the first consultation
    pays neither the load (about 11 s) nor the first-call set-up. Returns seconds taken."""
    t0 = time.monotonic()
    model = get_whisper_model()
    rng = np.random.default_rng(0)
    noise = (rng.standard_normal(16000) * 0.01).astype(np.float32)
    list(model.transcribe(noise, language="en", beam_size=1, vad_filter=False)[0])
    return time.monotonic() - t0


def _to_mono_float32(audio: Any) -> np.ndarray:
    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().numpy()
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=0) if audio.shape[0] < audio.shape[-1] else audio.mean(axis=-1)
    return audio


def _segments(samples: np.ndarray, beam: Optional[int], words: bool):
    common = dict(language="en", beam_size=beam or beam_size(), initial_prompt=SCENE_PROMPT,
                  condition_on_previous_text=False, word_timestamps=words)
    batch = batch_size()
    if batch > 1:
        segments, _info = _get_pipeline().transcribe(samples, batch_size=batch, **common)
    else:
        segments, _info = get_whisper_model().transcribe(samples, vad_filter=_env_on("WHISPER_VAD"), **common)
    return segments


def transcribe_english(audio: Any, beam_size: Optional[int] = None) -> str:
    """Transcribes 16 kHz mono audio (numpy array or torch tensor) to English text."""
    samples = _to_mono_float32(audio)
    if samples.size == 0:
        return ""
    return " ".join(s.text.strip() for s in _segments(samples, beam_size, words=False)).strip()


def transcribe_english_words(audio: Any, beam_size: Optional[int] = None,
                             on_progress: Optional[Callable[[float], None]] = None) -> List[Dict[str, Any]]:
    """
    Transcribes a whole recording once and returns words with times in seconds:
    [{"start", "end", "word"}]. Whisper pads every call to a 30 s window, so
    calling it once per short speaker turn cost about 12 s a turn on CPU
    (182 s for a 62 s consultation); one pass over the file is far cheaper.
    on_progress(seconds_done) is called as each piece is finished.
    """
    samples = _to_mono_float32(audio)
    if samples.size == 0:
        return []
    words = []
    for seg in _segments(samples, beam_size, words=True):
        for w in seg.words or []:
            if w.word.strip():
                words.append({"start": float(w.start), "end": float(w.end), "word": w.word.strip()})
        if on_progress is not None:
            try:
                on_progress(float(seg.end))
            except Exception as exc:  # progress reporting must never stop transcription
                logger.debug(f"on_progress failed: {exc}")
    return words


def assign_words_to_turns(words: List[Dict[str, Any]], turns: List[Dict[str, Any]]) -> List[str]:
    """
    Gives each word to the turn whose time span holds the word's midpoint, or to
    the nearest turn when none does, so no spoken word is dropped. Returns one
    text per turn, in turn order.
    """
    texts: List[List[str]] = [[] for _ in turns]
    if not turns:
        return []
    for w in words:
        mid = (w["start"] + w["end"]) / 2
        best, best_dist = 0, float("inf")
        for i, t in enumerate(turns):
            start, end = float(t["start_sec"]), float(t["end_sec"])
            dist = 0.0 if start <= mid <= end else min(abs(mid - start), abs(mid - end))
            if dist < best_dist:
                best, best_dist = i, dist
        texts[best].append(w["word"])
    return [" ".join(t) for t in texts]
