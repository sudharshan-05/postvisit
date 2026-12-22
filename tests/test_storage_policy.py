"""Startup storage policy (api/storage_check.py)."""

import pytest

import api.storage_check as sc


def _status(ok, configured):
    return lambda: {"mode": "x", "ok": ok, "configured": configured, "detail": "d"}


def test_production_refuses_unreachable_supabase(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setattr(sc, "check_storage", _status(False, True))
    with pytest.raises(sc.StorageUnavailable):
        sc.enforce_storage_policy()


def test_production_refuses_in_memory_unless_explicitly_allowed(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("ALLOW_IN_MEMORY_STORAGE", raising=False)
    monkeypatch.setattr(sc, "check_storage", _status(False, False))
    with pytest.raises(sc.StorageUnavailable):
        sc.enforce_storage_policy()
    monkeypatch.setenv("ALLOW_IN_MEMORY_STORAGE", "1")
    assert sc.enforce_storage_policy()["configured"] is False


def test_test_env_only_logs(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setattr(sc, "check_storage", _status(False, True))
    assert sc.enforce_storage_policy()["ok"] is False


def test_health_reports_storage_mode():
    from fastapi.testclient import TestClient
    from api.main import app
    with TestClient(app) as c:
        body = c.get("/health").json()
    assert body["storage"] == "in_memory"
