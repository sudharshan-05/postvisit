"""
Upload language and patient link (found in Step C: every upload was transcribed
as Tamil, English included, and no upload was linked to a patient).
"""

import io

import numpy as np
import pytest
import torch
from fastapi.testclient import TestClient

from api.main import app
from api.repositories.consultation_repository import get_consultation_repository
from api.services.consultation_service import get_consultation_service

client = TestClient(app)
DOCTOR = {"X-User-Role": "doctor", "X-User-Id": "dr_lang", "X-Doctor-Name": "Dr. Lang"}


@pytest.fixture
def queued(monkeypatch):
    jobs = []
    svc = get_consultation_service()
    monkeypatch.setattr(svc.worker, "enqueue", lambda **kw: jobs.append(kw))
    return jobs


def _upload(data):
    return client.post("/api/v1/consultations/process", headers=DOCTOR, data=data,
                       files={"file": ("visit.wav", io.BytesIO(b"RIFF0000WAVE"), "audio/wav")})


def test_upload_stores_language_and_patient_and_passes_language_to_worker(queued):
    r = _upload({"language": "en", "patient_id": "PT-LANG-1"})
    assert r.status_code == 200, r.text
    row = get_consultation_repository().get_by_id(r.json()["consultation_id"])
    assert row["language"] == "en" and row["patient_id"] == "PT-LANG-1"
    assert queued[-1]["language"] == "en"


def test_upload_defaults_to_tamil(queued):
    r = _upload({})
    assert r.status_code == 200, r.text
    assert get_consultation_repository().get_by_id(r.json()["consultation_id"])["language"] == "ta"


def test_upload_rejects_unsupported_language(queued):
    r = _upload({"language": "fr"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "UNSUPPORTED_LANGUAGE"
    assert not queued


def test_english_turns_use_whisper_not_indicconformer(monkeypatch):
    import src.asr_english as asr_en
    import src.diarization as diar

    calls = []
    # One Whisper pass per recording (not per turn); words come back with times.
    monkeypatch.setattr(asr_en, "transcribe_english_words",
                        lambda audio, **kw: calls.append(1) or [{"start": 0.5, "end": 0.9, "word": "take"},
                                                                 {"start": 1.0, "end": 1.6, "word": "paracetamol"}])
    monkeypatch.setattr(diar, "get_model", lambda: pytest.fail("IndicConformer must not run for English"))
    t = np.linspace(0, 30, 16000 * 3)
    wav = torch.tensor(0.3 * np.sin(2 * np.pi * 220 * t), dtype=torch.float32).unsqueeze(0)
    res = diar.diarize_and_transcribe(wav, sample_rate=16000, language="en")
    assert calls == [1], "Whisper must run exactly once per recording"
    assert "paracetamol" in res["combined_transcript"]
