"""
PostVisit AI - live transcription: the consultation is transcribed while it is recorded.

Before, speech recognition started only after the whole recording was uploaded, so the
doctor waited for all of it after the visit (about 0.4 s per second of audio on the
clinic laptop, and longer on slower machines). Now:

1. The browser sends the recording in pieces every few seconds
   (POST /api/v1/consultations/live/{id}/chunk). The API appends each piece, in order,
   to UPLOAD_DIR/postvisit_live_<id>/stream.<ext>.
2. A LiveTranscriber thread runs where the speech models are loaded (the worker; inside
   the API in inline mode). It decodes the stream so far and transcribes each new
   stretch of about LIVE_WINDOW_SECONDS, cut at the quietest point near the end so no
   word is split. Results go to state.json in the same folder; the API reads it for
   GET .../live/{id}, so the doctor sees the transcript build up during the visit.
3. When the doctor stops, POST .../finish copies the recording and the words heard so
   far into a normal upload folder and queues the usual job. The job's speech step
   reuses those words and transcribes only the part not yet done (the last seconds).
   Speaker separation runs on the whole recording at that point (it takes well under
   a second), then the usual checks and extraction run.

Files are the channel between the API and the worker, so this works in both worker
modes without a database table. Tamil: the live view is shown the same way, but the
job transcribes the recording again turn by turn, because IndicConformer gives no word
times to split live text into speaker turns.

Environment: LIVE_WINDOW_SECONDS (default 20), LIVE_MAX_WINDOW_SECONDS (default 28),
LIVE_SESSION_IDLE_HOURS (default 3: an abandoned recording is deleted after this).
"""

import json
import logging
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000
PREFIX = "postvisit_live_"
# What browsers' MediaRecorder produces: webm/ogg (Chrome, Firefox), mp4 (Safari).
ALLOWED_EXTENSIONS = {".webm", ".ogg", ".mp4", ".m4a", ".wav"}
MAX_CHUNK_BYTES = 8 * 1024 * 1024
CUT_SEARCH_SECONDS = 6.0
LIVE_WORDS_FILE = "live_words.json"


def window_seconds() -> float:
    return float(os.getenv("LIVE_WINDOW_SECONDS", "20") or 20)


def max_window_seconds() -> float:
    return max(window_seconds() + 2.0, float(os.getenv("LIVE_MAX_WINDOW_SECONDS", "28") or 28))


def idle_limit_seconds() -> float:
    return float(os.getenv("LIVE_SESSION_IDLE_HOURS", "3") or 3) * 3600


def live_root() -> Path:
    from src.workflow.job_runner import upload_dir
    return upload_dir()


class LiveError(Exception):
    """A request the API answers with an error code and HTTP status."""

    def __init__(self, code: str, message: str, status: int = 400, **extra: Any):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra


# ------------------------------------------------------------------ small file helpers

def _write_json(path: Path, data: Dict[str, Any]) -> None:
    """Write atomically. On Windows a replace fails while a reader has the file open: retry."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.02 * (attempt + 1))
    tmp.unlink(missing_ok=True)
    raise OSError(f"Could not write {path.name}")


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    for attempt in range(10):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.02 * (attempt + 1))
    return None


def _now() -> float:
    return time.time()


# ------------------------------------------------------------------ API side

_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(session_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(session_id, threading.Lock())


def _session_dir(session_id: str, root: Optional[Path] = None) -> Path:
    try:
        sid = str(uuid.UUID(str(session_id)))  # also stops any path tricks in the id
    except ValueError:
        raise LiveError("LIVE_SESSION_NOT_FOUND", "No such live recording.", 404)
    return (root or live_root()) / f"{PREFIX}{sid}"


def _owned(session_id: str, owner: str, root: Optional[Path] = None):
    folder = _session_dir(session_id, root)
    meta = _read_json(folder / "meta.json")
    # Someone else's session is reported as missing, so ids cannot be probed.
    if not meta or meta.get("owner") != owner:
        raise LiveError("LIVE_SESSION_NOT_FOUND", "No such live recording.", 404)
    if (folder / "finished").exists() or (folder / "cancelled").exists():
        raise LiveError("LIVE_SESSION_CLOSED", "This live recording was already finished or cancelled.", 409)
    return folder, meta


def create_session(owner: str, language: str, patient_id: Optional[str], extension: str,
                   root: Optional[Path] = None) -> Dict[str, Any]:
    ext = extension.lower() if extension.startswith(".") else f".{extension.lower()}"
    if ext not in ALLOWED_EXTENSIONS:
        raise LiveError("UNSUPPORTED_FILE_TYPE", f"Live recording format must be one of {sorted(ALLOWED_EXTENSIONS)}.", 415)
    sid = str(uuid.uuid4())
    folder = _session_dir(sid, root)
    folder.mkdir(parents=True, exist_ok=False)
    meta = {"session_id": sid, "owner": owner, "language": language, "patient_id": patient_id,
            "stream": f"stream{ext}", "next_seq": 0, "bytes": 0,
            "created_at": _now(), "updated_at": _now()}
    (folder / meta["stream"]).touch()
    _write_json(folder / "meta.json", meta)
    logger.info(f"[LIVE] Session {sid} started ({language}).")
    return meta


def append_chunk(session_id: str, owner: str, seq: int, data: bytes, max_total_bytes: int,
                 root: Optional[Path] = None) -> Dict[str, Any]:
    """Appends piece number `seq` (0, 1, 2, ...). A piece sent again is acknowledged and
    ignored, so the browser can safely retry; a gap is refused with the number expected."""
    with _lock(str(session_id)):
        folder, meta = _owned(session_id, owner, root)
        expected = int(meta["next_seq"])
        if seq < expected:
            return {"next_seq": expected, "bytes": meta["bytes"], "duplicate": True}
        if seq > expected:
            raise LiveError("LIVE_CHUNK_OUT_OF_ORDER", f"Expected piece {expected}, got {seq}.", 409,
                            expected_seq=expected)
        if not data:
            raise LiveError("EMPTY_CHUNK", "The piece is empty.", 400)
        if len(data) > MAX_CHUNK_BYTES:
            raise LiveError("CHUNK_TOO_LARGE", "A piece may be at most 8 MB.", 413)
        if meta["bytes"] + len(data) > max_total_bytes:
            raise LiveError("FILE_TOO_LARGE", "The recording is larger than the upload limit.", 413)
        with open(folder / meta["stream"], "ab") as fh:
            fh.write(data)
        meta.update(next_seq=expected + 1, bytes=meta["bytes"] + len(data), updated_at=_now())
        _write_json(folder / "meta.json", meta)
        return {"next_seq": meta["next_seq"], "bytes": meta["bytes"], "duplicate": False}


def session_status(session_id: str, owner: str, root: Optional[Path] = None) -> Dict[str, Any]:
    folder, meta = _owned(session_id, owner, root)
    state = _read_json(folder / "state.json") or {}
    return {
        "session_id": meta["session_id"],
        "language": meta["language"],
        "next_seq": meta["next_seq"],
        "received_bytes": meta["bytes"],
        "received_seconds": state.get("received_seconds", 0.0),
        "transcribed_seconds": state.get("committed_seconds", 0.0),
        "segments": state.get("segments", []),
        "error": state.get("error"),
    }


def finish_session(session_id: str, owner: str, last_seq: int,
                   root: Optional[Path] = None) -> Dict[str, Any]:
    """Closes the session and moves its recording and live words into a normal upload
    folder. Returns {media_path, live_transcript_path, meta} for the job queue."""
    with _lock(str(session_id)):
        folder, meta = _owned(session_id, owner, root)
        if int(meta["next_seq"]) != int(last_seq) + 1:
            raise LiveError("LIVE_CHUNKS_MISSING",
                            f"Pieces up to {last_seq} were announced but only {int(meta['next_seq'])} arrived.",
                            409, expected_seq=int(meta["next_seq"]))
        if not meta["bytes"]:
            raise LiveError("EMPTY_FILE", "Nothing was recorded.", 400)
        (folder / "finished").touch()  # the live transcriber leaves this session alone now
        state = _read_json(folder / "state.json") or {}
        target = Path(tempfile.mkdtemp(prefix="postvisit_upload_", dir=str(root or live_root())))
        ext = Path(meta["stream"]).suffix
        media = target / f"upload{ext}"
        shutil.copyfile(folder / meta["stream"], media)
        words_path = target / LIVE_WORDS_FILE
        _write_json(words_path, {
            "language": meta["language"],
            "committed_seconds": float(state.get("committed_seconds", 0.0)),
            "words": state.get("words", []),
            "segments": state.get("segments", []),
        })
    shutil.rmtree(folder, ignore_errors=True)  # a file still open by the transcriber is swept later
    logger.info(f"[LIVE] Session {meta['session_id']} finished: {meta['bytes']} bytes, "
                f"{float(state.get('committed_seconds', 0.0)):.1f}s already transcribed.")
    return {"media_path": str(media), "live_transcript_path": str(words_path), "meta": meta}


def cancel_session(session_id: str, owner: str, root: Optional[Path] = None) -> None:
    with _lock(str(session_id)):
        folder, _meta = _owned(session_id, owner, root)
        (folder / "cancelled").touch()
    shutil.rmtree(folder, ignore_errors=True)


def load_live_words(path: Optional[str]) -> Optional[Dict[str, Any]]:
    """The words a live session heard, for the job's speech step; None when unusable."""
    if not path:
        return None
    data = _read_json(Path(path))
    if not data or not isinstance(data.get("words"), list):
        return None
    return data


# ------------------------------------------------------------------ worker side

def decode_stream(path: Path) -> np.ndarray:
    """Decodes a recording that may still be growing to 16 kHz mono float32. A piece cut
    mid-frame at the end is ignored: it is decoded on the next pass, once complete."""
    import av

    chunks: List[np.ndarray] = []
    try:
        container = av.open(str(path))
    except Exception:
        return np.zeros(0, dtype=np.float32)
    try:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            return np.zeros(0, dtype=np.float32)
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        try:
            for frame in container.decode(stream):
                for out in resampler.resample(frame):
                    chunks.append(out.to_ndarray().reshape(-1))
        except Exception as exc:  # truncated last piece
            logger.debug(f"[LIVE] Decode stopped early (stream still growing): {exc}")
    finally:
        container.close()
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32)


def choose_cut(samples: np.ndarray, start_s: float, available_s: float) -> float:
    """Where to end the next window: the quietest 100 ms in the last CUT_SEARCH_SECONDS
    before min(available audio, start + LIVE_MAX_WINDOW_SECONDS), so no word is cut."""
    hard_end = min(available_s - 0.25, start_s + max_window_seconds())
    low = max(start_s + 1.0, hard_end - CUT_SEARCH_SECONDS)
    a, b = int(low * SAMPLE_RATE), int(hard_end * SAMPLE_RATE)
    frame = SAMPLE_RATE // 10
    seg = samples[a:b]
    if len(seg) < frame:
        return round(hard_end, 3)
    n = len(seg) // frame
    energy = (seg[: n * frame].reshape(n, frame) ** 2).mean(axis=1)
    i = int(np.argmin(energy))
    return round((a + i * frame + frame / 2) / SAMPLE_RATE, 3)


def _peak_normalize(samples: np.ndarray) -> np.ndarray:
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    return samples if peak < 1e-6 else (samples / peak * 0.891).astype(np.float32)  # -1 dBFS, as uploads


def default_transcribe(samples: np.ndarray, language: str) -> Dict[str, Any]:
    """One window: English through Whisper (words with times), Tamil through IndicConformer (text)."""
    if (language or "").lower().startswith("en"):
        from src.asr_english import transcribe_english_words
        words = transcribe_english_words(samples)
        return {"words": words, "text": " ".join(w["word"] for w in words)}
    import torch
    from src.asr import get_model
    with torch.no_grad():
        out = get_model()(torch.from_numpy(samples).unsqueeze(0), language or "ta", decoding="ctc")
    text = out[0] if isinstance(out, (list, tuple)) and out else (out.get("text", "") if isinstance(out, dict) else str(out))
    return {"words": [], "text": str(text).strip()}


class LiveTranscriber:
    """Transcribes open live sessions window by window. One thread for all sessions."""

    def __init__(self, root: Optional[Path] = None,
                 transcribe: Optional[Callable[[np.ndarray, str], Dict[str, Any]]] = None,
                 poll_seconds: float = 1.0):
        self.root = root
        self.transcribe = transcribe or default_transcribe
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="pv-live-asr", daemon=True)
        self._thread.start()
        logger.info("[LIVE] Live transcriber started.")

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_seconds):
            try:
                self.run_once()
            except Exception as exc:
                logger.error(f"[LIVE] Pass failed: {exc}", exc_info=True)

    def run_once(self) -> int:
        """One pass over all sessions. Returns how many windows were transcribed."""
        root = self.root or live_root()
        done = 0
        for folder in sorted(root.glob(f"{PREFIX}*")):
            try:
                done += 1 if self.step(folder) else 0
            except Exception as exc:
                logger.error(f"[LIVE] {folder.name}: {exc}", exc_info=True)
                state = _read_json(folder / "state.json") or {}
                state["error"] = "Live transcription failed for part of the recording; it will be transcribed after you stop."
                try:
                    _write_json(folder / "state.json", state)
                except OSError:
                    pass
        return done

    def step(self, folder: Path) -> bool:
        closed = (folder / "finished").exists() or (folder / "cancelled").exists()
        meta = _read_json(folder / "meta.json")
        if closed or not meta:
            # Left behind because a file was still open when it was closed: sweep it.
            if closed or (folder.stat().st_mtime < _now() - 600):
                shutil.rmtree(folder, ignore_errors=True)
            return False
        if _now() - float(meta.get("updated_at") or 0) > idle_limit_seconds():
            logger.warning(f"[LIVE] Session {meta.get('session_id')} abandoned; deleting it.")
            shutil.rmtree(folder, ignore_errors=True)
            return False
        stream = folder / meta["stream"]
        size = stream.stat().st_size if stream.exists() else 0
        state = _read_json(folder / "state.json") or {"committed_seconds": 0.0, "words": [], "segments": [],
                                                     "decoded_bytes": 0, "received_seconds": 0.0}
        committed = float(state.get("committed_seconds", 0.0))
        if size == 0:
            return False
        if size == state.get("decoded_bytes") and state.get("received_seconds", 0.0) - committed < window_seconds():
            return False  # nothing new, and not enough waiting for a window
        samples = decode_stream(stream)
        available = len(samples) / SAMPLE_RATE
        state.update(decoded_bytes=size, received_seconds=round(available, 2))
        if available - committed < window_seconds():
            _write_json(folder / "state.json", state)
            return False
        end = choose_cut(samples, committed, available)
        window = _peak_normalize(samples[int(committed * SAMPLE_RATE): int(end * SAMPLE_RATE)])
        t0 = time.monotonic()
        result = self.transcribe(window, meta.get("language") or "ta")
        took = time.monotonic() - t0
        if (folder / "finished").exists() or (folder / "cancelled").exists():
            return False  # the job took over meanwhile; it transcribes from the last saved point
        state["words"] = state.get("words", []) + [
            {"start": round(w["start"] + committed, 3), "end": round(w["end"] + committed, 3), "word": w["word"]}
            for w in result.get("words", [])]
        if result.get("text"):
            state["segments"] = state.get("segments", []) + [
                {"start": round(committed, 2), "end": round(end, 2), "text": result["text"]}]
        state.update(committed_seconds=round(end, 3), last_window_seconds=round(end - committed, 2),
                     last_window_took=round(took, 2), error=None)
        _write_json(folder / "state.json", state)
        logger.info(f"[LIVE] {meta.get('session_id')}: {committed:.1f}-{end:.1f}s transcribed in {took:.1f}s.")
        return True


_transcriber: Optional[LiveTranscriber] = None
_transcriber_lock = threading.Lock()


def start_live_transcriber() -> Optional[LiveTranscriber]:
    """Starts the process's live transcriber once (where the jobs run). LIVE_TRANSCRIPTION=off disables it."""
    global _transcriber
    if os.getenv("LIVE_TRANSCRIPTION", "on").strip().lower() in ("0", "off", "false", "no"):
        return None
    with _transcriber_lock:
        if _transcriber is None:
            _transcriber = LiveTranscriber()
            _transcriber.start()
        return _transcriber


def stop_live_transcriber() -> None:
    global _transcriber
    with _transcriber_lock:
        if _transcriber is not None:
            _transcriber.stop()
            _transcriber = None
