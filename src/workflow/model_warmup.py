"""
PostVisit AI - keep the speech models loaded.

Before, Whisper was loaded by the first consultation that needed it (about 11 s on the
clinic laptop), and IndicConformer likewise for Tamil. Now the process that runs jobs
loads them at start, in the background, and runs one second of audio through Whisper
so its first real call is not slower either. They then stay in memory for the life of
the process.

PRELOAD_MODELS: comma list of "en" (Whisper) and "ta" (IndicConformer); default "en,ta";
"off" loads nothing early. Skipped by default under APP_ENV=test.
"""

import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_status: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_thread: Optional[threading.Thread] = None


def requested_models() -> List[str]:
    raw = os.getenv("PRELOAD_MODELS")
    if raw is None:
        if os.getenv("APP_ENV", "").strip().lower() == "test":
            return []
        raw = "en,ta"
    raw = raw.strip().lower()
    if raw in ("", "0", "off", "false", "no", "none"):
        return []
    return [m.strip() for m in raw.split(",") if m.strip() in ("en", "ta")]


def _load(lang: str) -> None:
    with _lock:
        _status[lang] = {"state": "loading"}
    t0 = time.monotonic()
    try:
        if lang == "en":
            from src.asr_english import warm_up
            warm_up()
        else:
            from src.asr import get_model
            get_model()
        took = round(time.monotonic() - t0, 1)
        with _lock:
            _status[lang] = {"state": "loaded", "seconds": took}
        logger.info(f"[WARMUP] Speech model '{lang}' ready in {took}s; it stays loaded.")
    except Exception as exc:  # the job loads it on first use instead, as before
        with _lock:
            _status[lang] = {"state": "failed", "error": type(exc).__name__}
        logger.error(f"[WARMUP] Could not preload speech model '{lang}': {exc}")


def preload_models_in_background() -> Optional[threading.Thread]:
    """Starts loading the requested models once per process; returns the thread (or None)."""
    global _thread
    models = requested_models()
    if not models:
        return None
    with _lock:
        if _thread is not None:
            return _thread
        for m in models:
            _status[m] = {"state": "queued"}

        def run() -> None:
            for m in models:
                _load(m)

        _thread = threading.Thread(target=run, name="pv-model-warmup", daemon=True)
        _thread.start()
        return _thread


def model_status() -> Dict[str, Dict[str, Any]]:
    with _lock:
        return {k: dict(v) for k, v in _status.items()}
