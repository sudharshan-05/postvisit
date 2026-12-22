"""
PostVisit AI - English ASR (faster-whisper, open source, CPU int8).

IndicConformer, used for Tamil, has no English, so English consultations are
transcribed with Whisper large-v3-turbo through faster-whisper (MIT licence).

Settings (environment):
  WHISPER_MODEL         default "large-v3-turbo"
  WHISPER_COMPUTE_TYPE  default "int8" (CPU)
  WHISPER_BEAM_SIZE     default 5

The prompt only sets the scene. It deliberately lists no drug names: biasing the
decoder toward a drug list could make it write a listed drug that was not said.
"""

import logging
import os
import threading
from typing import Any, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_WHISPER_MODEL = "large-v3-turbo"
SCENE_PROMPT = "A doctor and a patient talking in a clinic in India."

_model = None
_lock = threading.Lock()


def get_whisper_model():
    """Loads the Whisper model once per process (thread-safe)."""
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel

            name = os.getenv("WHISPER_MODEL", DEFAULT_WHISPER_MODEL)
            compute = os.getenv("WHISPER_COMPUTE_TYPE", "int8")
            logger.info(f"[ASR-EN] Loading faster-whisper model '{name}' ({compute}, CPU)...")
            _model = WhisperModel(name, device="cpu", compute_type=compute,
                                  cpu_threads=os.cpu_count() or 4)
            logger.info("[ASR-EN] Model loaded.")
        return _model


def _to_mono_float32(audio: Any) -> np.ndarray:
    if hasattr(audio, "detach"):
        audio = audio.detach().cpu().numpy()
    audio = np.asarray(audio, dtype=np.float32)
    if audio.ndim > 1:
        audio = audio.mean(axis=0) if audio.shape[0] < audio.shape[-1] else audio.mean(axis=-1)
    return audio


def transcribe_english(audio: Any, beam_size: Optional[int] = None) -> str:
    """Transcribes 16 kHz mono audio (numpy array or torch tensor) to English text."""
    samples = _to_mono_float32(audio)
    if samples.size == 0:
        return ""
    model = get_whisper_model()
    segments, _info = model.transcribe(
        samples,
        language="en",
        beam_size=beam_size or int(os.getenv("WHISPER_BEAM_SIZE", "5")),
        initial_prompt=SCENE_PROMPT,
        condition_on_previous_text=False,
        vad_filter=False,
    )
    return " ".join(s.text.strip() for s in segments).strip()


def transcribe_english_words(audio: Any, beam_size: Optional[int] = None) -> List[Dict[str, Any]]:
    """
    Transcribes a whole recording once and returns words with times in seconds:
    [{"start", "end", "word"}]. Whisper pads every call to a 30 s window, so
    calling it once per short speaker turn cost about 12 s a turn on CPU
    (182 s for a 62 s consultation); one pass over the file takes about 25 s.
    """
    samples = _to_mono_float32(audio)
    if samples.size == 0:
        return []
    model = get_whisper_model()
    segments, _info = model.transcribe(
        samples,
        language="en",
        beam_size=beam_size or int(os.getenv("WHISPER_BEAM_SIZE", "5")),
        initial_prompt=SCENE_PROMPT,
        condition_on_previous_text=False,
        vad_filter=False,
        word_timestamps=True,
    )
    words = []
    for seg in segments:
        for w in seg.words or []:
            if w.word.strip():
                words.append({"start": float(w.start), "end": float(w.end), "word": w.word.strip()})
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
