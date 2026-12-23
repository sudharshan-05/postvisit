"""
Route audit: under production auth rules, every API route must reject a request
that carries no token. Only the explicit public allowlist may answer.

Found in the Step C live run: GET /api/v1/consultations answered 200 with no token,
and doctor sign-off accepted any name in the request body.
"""

import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from api.auth import create_test_jwt
from api.main import app

PUBLIC = {
    "/", "/health", "/api/v1/health",
    # Readiness probe for Docker and the proxy (docs/reliability.md): database up or not, no data.
    "/ready",
    # Legacy static dashboard HTML (api/main.py). It serves a page only; every data
    # call that page makes goes through the authenticated API routes below.
    "/app", "/dashboard",
}

client = TestClient(app)


def _api_routes(routes):
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif hasattr(r, "original_router"):  # include_router wrapper in this FastAPI version
            yield from _api_routes(r.original_router.routes)


def _routes():
    seen = set()
    for r in _api_routes(app.routes):
        if r.path in PUBLIC:
            continue
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            if (m, r.path) not in seen:
                seen.add((m, r.path))
                yield m, r.path


def test_audit_covers_the_api():
    assert len(list(_routes())) > 50


@pytest.fixture
def production_auth(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")


@pytest.mark.parametrize("method,path", list(_routes()))
def test_route_requires_token(production_auth, method, path):
    url = re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path)
    r = client.request(method, url)
    assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a token"


def test_patient_token_cannot_use_consultation_routes(production_auth):
    tok = create_test_jwt(role="patient", user_id="PT-AUDIT")
    r = client.get("/api/v1/consultations", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_signoff_uses_verified_identity_not_request_body(production_auth, monkeypatch):
    from api.services import consultation_service as cs

    seen = {}

    def fake_review(self, consultation_id, doctor_name, **kw):
        seen["doctor_name"] = doctor_name
        return cs.DoctorReviewResponse(consultation_id=consultation_id, status="completed",
                                       reviewed_by=doctor_name, decision="approved", message="ok")

    monkeypatch.setattr(cs.ConsultationService, "review_consultation", fake_review)
    tok = create_test_jwt(role="doctor", user_id="DR-REAL", email="dr.real@postvisit.invalid")
    r = client.post("/api/v1/consultations/abc/review",
                    headers={"Authorization": f"Bearer {tok}"},
                    json={"doctor_name": "Dr. Impostor", "decision": "approved"})
    assert r.status_code == 200, r.text
    assert seen["doctor_name"] != "Dr. Impostor"
    assert "real" in seen["doctor_name"].lower()
