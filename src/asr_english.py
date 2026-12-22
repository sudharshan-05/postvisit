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
from typing import Any, Optional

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
