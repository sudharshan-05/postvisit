"""Live transcription during the visit, the faster Whisper settings, model preloading and the
speech-recognition progress figure (docs/latency.md). No real speech model is loaded."""
import io
import json
import uuid
import wave

import numpy as np
import pytest
from fastapi.testclient import TestClient

import api.routes.consultations as routes
from api.main import app
from api.repositories.consultation_repository import ConsultationRepository
from api.repositories.workflow_repository import WorkflowRepository
from src import asr_english
from src import live_transcription as live
from src.diarization import _english_words
from src.workflow import model_warmup

client = TestClient(app)
DOC_A = {"X-User-Role": "doctor", "X-User-Id": "dr_live_a", "X-Doctor-Name": "Dr. A"}
DOC_B = {"X-User-Role": "doctor", "X-User-Id": "dr_live_b", "X-Doctor-Name": "Dr. B"}
SR = 16000


def _speechlike(seconds: float, gaps=()) -> np.ndarray:
    """Noise bursts standing in for speech, silent over the given (start, end) gaps."""
    rng = np.random.default_rng(1)
    x = (rng.standard_normal(int(seconds * SR)) * 0.3).astype(np.float32)
    for a, b in gaps:
        x[int(a * SR): int(b * SR)] = 0.0
    return x


def _wav_bytes(samples: np.ndarray) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buf.getvalue()


@pytest.fixture
def upload_root(monkeypatch, tmp_path):
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path))
    return tmp_path


def _start(headers=DOC_A, language="en", ext=".webm"):
    r = client.post("/api/v1/consultations/live", data={"language": language, "extension": ext}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["session_id"]


# ---------------------------------------------------------------- API: pieces, order, ownership

def test_pieces_are_appended_in_order_and_a_resent_piece_is_ignored(upload_root):
    sid = _start()
    url = f"/api/v1/consultations/live/{sid}/chunk"
    assert client.post(url, params={"seq": 0}, content=b"aaa", headers=DOC_A).json()["next_seq"] == 1
    assert client.post(url, params={"seq": 1}, content=b"bbb", headers=DOC_A).json()["next_seq"] == 2
    again = client.post(url, params={"seq": 1}, content=b"bbb", headers=DOC_A).json()
    assert again["duplicate"] is True and again["next_seq"] == 2
    gap = client.post(url, params={"seq": 3}, content=b"ddd", headers=DOC_A)
    assert gap.status_code == 409 and gap.json()["error"]["expected_seq"] == 2
    stream = upload_root / f"{live.PREFIX}{sid}" / "stream.webm"
    assert stream.read_bytes() == b"aaabbb"


def test_another_doctor_cannot_see_or_feed_a_live_recording(upload_root):
    sid = _start(DOC_A)
    assert client.get(f"/api/v1/consultations/live/{sid}", headers=DOC_B).status_code == 404
    r = client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": 0}, content=b"x", headers=DOC_B)
    assert r.status_code == 404
    assert client.get(f"/api/v1/consultations/live/{sid}", headers=DOC_A).status_code == 200


def test_a_session_id_cannot_reach_outside_the_upload_folder(upload_root):
    r = client.get("/api/v1/consultations/live/..%2F..%2Fetc", headers=DOC_A)
    assert r.status_code == 404


def test_finish_refuses_when_pieces_are_missing(upload_root):
    sid = _start()
    client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": 0}, content=b"a", headers=DOC_A)
    r = client.post(f"/api/v1/consultations/live/{sid}/finish", json={"last_seq": 2}, headers=DOC_A)
    assert r.status_code == 409 and r.json()["error"]["code"] == "LIVE_CHUNKS_MISSING"


def test_finish_queues_the_consultation_with_the_words_heard_live(upload_root, monkeypatch):
    from api.services.consultation_service import get_consultation_service
    svc = get_consultation_service()
    queued = []
    monkeypatch.setattr(svc.worker, "enqueue", lambda **kw: queued.append(kw))
    app.dependency_overrides[routes.get_consultation_service] = lambda: svc
    try:
        sid = _start()
        for i, piece in enumerate([b"one", b"two"]):
            client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": i}, content=piece, headers=DOC_A)
        folder = upload_root / f"{live.PREFIX}{sid}"
        live._write_json(folder / "state.json", {"committed_seconds": 21.5, "received_seconds": 30.0,
                                                 "words": [{"start": 0.5, "end": 0.9, "word": "Hello"}],
                                                 "segments": [{"start": 0, "end": 21.5, "text": "Hello"}]})
        r = client.post(f"/api/v1/consultations/live/{sid}/finish", json={"last_seq": 1}, headers=DOC_A)
    finally:
        app.dependency_overrides.pop(routes.get_consultation_service, None)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "queued"
    job = queued[0]
    assert job["language"] == "en" and open(job["media_path"], "rb").read() == b"onetwo"
    words = json.loads(open(job["live_transcript_path"], encoding="utf-8").read())
    assert words["committed_seconds"] == 21.5 and words["words"][0]["word"] == "Hello"
    assert not folder.exists()  # the live folder is gone; the recording lives in the upload folder
    assert client.get(f"/api/v1/consultations/live/{sid}", headers=DOC_A).status_code == 404


def test_cancel_deletes_the_recording(upload_root):
    sid = _start()
    client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": 0}, content=b"a", headers=DOC_A)
    assert client.delete(f"/api/v1/consultations/live/{sid}", headers=DOC_A).status_code == 200
    assert not (upload_root / f"{live.PREFIX}{sid}").exists()


def test_unsupported_container_is_refused(upload_root):
    r = client.post("/api/v1/consultations/live", data={"language": "en", "extension": ".exe"}, headers=DOC_A)
    assert r.status_code == 415


# ---------------------------------------------------------------- the transcriber

def test_cut_point_is_the_pause_not_the_middle_of_a_word():
    samples = _speechlike(40.0, gaps=[(24.0, 24.6)])
    cut = live.choose_cut(samples, 0.0, 40.0)
    assert 24.0 <= cut <= 24.6


def test_transcriber_commits_windows_and_the_api_shows_them(upload_root, monkeypatch):
    monkeypatch.setenv("LIVE_WINDOW_SECONDS", "20")
    monkeypatch.setenv("LIVE_MAX_WINDOW_SECONDS", "28")
    calls = []

    def fake_transcribe(samples, language):
        calls.append(len(samples) / SR)
        return {"words": [{"start": 1.0, "end": 1.4, "word": "fever"}], "text": "fever"}

    sid = _start(ext=".wav")
    audio = _speechlike(50.0, gaps=[(25.0, 25.5), (45.0, 45.4)])
    client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": 0}, content=_wav_bytes(audio), headers=DOC_A)

    t = live.LiveTranscriber(root=upload_root, transcribe=fake_transcribe)
    assert t.run_once() == 1          # 0 .. ~25 s
    assert t.run_once() == 1          # ~25 .. ~45 s
    assert t.run_once() == 0          # about 5 s left: under one window, wait for more
    status = client.get(f"/api/v1/consultations/live/{sid}", headers=DOC_A).json()
    assert 44.9 <= status["transcribed_seconds"] <= 45.5
    assert [round(s["start"]) for s in status["segments"]] == [0, 25]
    assert status["received_seconds"] == pytest.approx(50.0, abs=0.1)
    state = json.loads((upload_root / f"{live.PREFIX}{sid}" / "state.json").read_text(encoding="utf-8"))
    # Word times are moved onto the recording's timeline.
    assert [w["start"] for w in state["words"]] == [1.0, pytest.approx(1.0 + calls[0], abs=0.01)]


def test_a_finished_session_is_left_to_the_job(upload_root):
    sid = _start(ext=".wav")
    client.post(f"/api/v1/consultations/live/{sid}/chunk", params={"seq": 0},
                content=_wav_bytes(_speechlike(30.0)), headers=DOC_A)
    (upload_root / f"{live.PREFIX}{sid}" / "finished").touch()
    t = live.LiveTranscriber(root=upload_root, transcribe=lambda s, l: pytest.fail("must not transcribe"))
    assert t.run_once() == 0
    assert not (upload_root / f"{live.PREFIX}{sid}").exists()  # swept


# ---------------------------------------------------------------- the job reuses live words

def test_job_transcribes_only_the_part_not_heard_live(monkeypatch):
    import torch
    seen = {}

    def fake_words(audio, beam_size=None, on_progress=None):
        seen["seconds"] = audio.shape[-1] / SR
        if on_progress:
            on_progress(1.0)
        return [{"start": 0.5, "end": 0.9, "word": "tail"}]

    monkeypatch.setattr(asr_english, "transcribe_english_words", fake_words)
    wav = torch.zeros(1, int(30 * SR))
    progress = []
    live_words = {"committed_seconds": 22.0, "words": [{"start": 3.0, "end": 3.4, "word": "early"}]}
    words = _english_words(wav, SR, live_words, progress.append)
    assert seen["seconds"] == pytest.approx(8.0)
    assert [w["word"] for w in words] == ["early", "tail"]
    assert words[1]["start"] == pytest.approx(22.5)
    assert progress == [22.0, 23.0]


def test_without_live_words_the_whole_recording_is_transcribed(monkeypatch):
    import torch
    seen = {}
    monkeypatch.setattr(asr_english, "transcribe_english_words",
                        lambda audio, beam_size=None, on_progress=None: seen.setdefault("s", audio.shape[-1] / SR) and [])
    _english_words(torch.zeros(1, int(12 * SR)), SR, None, None)
    assert seen["s"] == pytest.approx(12.0)


# ---------------------------------------------------------------- Whisper settings

def test_whisper_defaults_are_the_measured_fastest(monkeypatch):
    for name in ("WHISPER_BEAM_SIZE", "WHISPER_BATCH_SIZE", "WHISPER_CPU_THREADS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(asr_english.os, "cpu_count", lambda: 12)
    assert asr_english.beam_size() == 1
    assert asr_english.batch_size() == 8
    assert asr_english.cpu_threads() == 6


class _Seg:
    def __init__(self, start, end, words):
        self.start, self.end, self.text = start, end, " ".join(words)
        self.words = [type("W", (), {"start": start + i * 0.1, "end": start + i * 0.1 + 0.05, "word": w})()
                      for i, w in enumerate(words)]


def test_batched_pipeline_is_used_and_progress_is_reported(monkeypatch):
    used = {}

    class FakePipeline:
        def transcribe(self, samples, batch_size, **kw):
            used.update(batch=batch_size, beam=kw["beam_size"], words=kw["word_timestamps"])
            return iter([_Seg(0.0, 10.0, ["take"]), _Seg(12.0, 20.0, ["paracetamol"])]), None

    monkeypatch.delenv("WHISPER_BATCH_SIZE", raising=False)
    monkeypatch.delenv("WHISPER_BEAM_SIZE", raising=False)
    monkeypatch.setattr(asr_english, "_get_pipeline", lambda: FakePipeline())
    progress = []
    words = asr_english.transcribe_english_words(np.zeros(SR * 20, dtype=np.float32), on_progress=progress.append)
    assert used == {"batch": 8, "beam": 1, "words": True}
    assert [w["word"] for w in words] == ["take", "paracetamol"] and progress == [10.0, 20.0]


def test_batch_size_one_uses_the_plain_decoder_with_silence_skipping(monkeypatch):
    used = {}

    class FakeModel:
        def transcribe(self, samples, **kw):
            used.update(vad=kw["vad_filter"])
            return iter([_Seg(0.0, 2.0, ["hello"])]), None

    monkeypatch.setenv("WHISPER_BATCH_SIZE", "1")
    monkeypatch.delenv("WHISPER_VAD", raising=False)
    monkeypatch.setattr(asr_english, "get_whisper_model", lambda: FakeModel())
    assert asr_english.transcribe_english(np.zeros(SR, dtype=np.float32)) == "hello"
    assert used == {"vad": True}


# ---------------------------------------------------------------- preloading

def test_models_are_not_preloaded_under_tests_unless_asked(monkeypatch):
    monkeypatch.delenv("PRELOAD_MODELS", raising=False)
    monkeypatch.setenv("APP_ENV", "test")
    assert model_warmup.requested_models() == []
    monkeypatch.setenv("PRELOAD_MODELS", "en,ta")
    assert model_warmup.requested_models() == ["en", "ta"]
    monkeypatch.setenv("PRELOAD_MODELS", "off")
    assert model_warmup.requested_models() == []


def test_production_preloads_both_languages_by_default(monkeypatch):
    monkeypatch.delenv("PRELOAD_MODELS", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    assert model_warmup.requested_models() == ["en", "ta"]


# ---------------------------------------------------------------- progress figure

def test_progress_endpoint_shows_how_much_is_transcribed():
    from api.services.consultation_service import ConsultationService
    c_repo, w_repo = ConsultationRepository(), WorkflowRepository()
    cid = str(uuid.uuid4())
    c_repo.create(consultation_id=cid, original_filename="a.wav", media_type="audio/wav")
    run = w_repo.create_workflow_run(consultation_id=cid, workflow_version="1.0.0", metadata={})
    w_repo.update_workflow_run_status(workflow_run_id=run["id"], status="TRANSCRIBING", current_step="TRANSCRIBING")
    step = w_repo.create_workflow_step(workflow_run_id=run["id"], step_name="TRANSCRIBING", step_type="service")
    w_repo.update_step_progress(step["id"], {"audio_seconds": 120.0, "transcribed_seconds": 48.0, "progress": 0.4})
    svc = ConsultationService.__new__(ConsultationService)
    svc.repository, svc.workflow_repo = c_repo, w_repo
    progress = svc.get_consultation_progress(cid)
    first = progress.steps[0]
    assert first.step_id == "transcription" and first.status == "running"
    assert first.details == {"progress": 0.4, "transcribed_seconds": 48.0, "audio_seconds": 120.0}
    assert progress.current_step == "TRANSCRIBING"
