"""APP_ENV=test header identities are accepted only from this machine."""
import pytest
from fastapi.testclient import TestClient

from api.main import app

DOCTOR_ONLY = "/api/v1/consultations"


@pytest.fixture
def test_env(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")


def test_local_request_may_use_test_headers(test_env):
    with TestClient(app, client=("127.0.0.1", 50000)) as c:
        assert c.get(DOCTOR_ONLY, headers={"X-User-Role": "doctor"}).status_code == 200


@pytest.mark.parametrize("headers", [{"X-User-Role": "doctor"}, {}])
def test_remote_request_without_token_is_rejected(test_env, headers):
    # Before: any caller with no token was treated as a doctor in test mode.
    with TestClient(app, client=("203.0.113.7", 50000)) as c:
        assert c.get(DOCTOR_ONLY, headers=headers).status_code == 401


def test_health_reports_auth_mode(test_env, monkeypatch):
    with TestClient(app) as c:
        assert c.get("/health").json()["auth"] == "test-headers-local-only"
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOW_IN_MEMORY_STORAGE", "1")
    monkeypatch.setenv("SUPABASE_URL", "")
    with TestClient(app) as c:
        assert c.get("/health").json()["auth"] == "tokens"
