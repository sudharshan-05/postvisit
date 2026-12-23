"""
PostVisit AI - FastAPI Application Entry Point
Exposes RESTful endpoints for health checks, API metadata, and clinical consultation processing.
"""

import os
import sys
import logging
from pathlib import Path
from contextlib import asynccontextmanager

from typing import Optional
from fastapi import FastAPI, Request, status, Query, Depends
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from api.config import get_settings
from api.schemas.consultation import HealthResponse, RootResponse, ErrorResponse
from api.routes.consultations import router as consultations_router
from api.routes.summaries import router as summaries_router
from api.routes.guidelines import router as guidelines_router
from api.routes.patient import router as patient_router
from api.routes.doctor import router as doctor_router
from api.auth import get_verified_user

# Setup top-level application logger
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s [%(name)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("postvisit.api")

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifecycle manager.
    Logs startup configuration and initializes background worker with crash recovery.
    """
    logger.info("=" * 60)
    logger.info(f"Starting {settings.PROJECT_NAME} API v{settings.VERSION}")
    logger.info(f"Max Upload Size: {settings.MAX_UPLOAD_SIZE_MB} MB")
    logger.info(f"Allowed Media: {', '.join(sorted(settings.ALLOWED_EXTENSIONS))}")
    logger.info("=" * 60)

    from api.storage_check import enforce_storage_policy
    app.state.storage = enforce_storage_policy()  # refuses to start in production if storage is unsafe
    _HEALTH_CACHE["body"] = None  # /health reflects this startup, not an answer cached before it

    from api.auth import is_test_env
    if is_test_env():
        logger.warning("!" * 60)
        logger.warning("APP_ENV=test: requests WITHOUT a login token from this machine are accepted "
                       "as the doctor/patient named in X-User-Role headers. Never deploy like this.")
        logger.warning("!" * 60)

    # Processing: WORKER_MODE=inline runs the job queue in this process; external only queues
    # and a separate worker process runs the jobs (docs/reliability.md, section 3).
    from src.workflow.worker import get_background_worker, worker_mode
    try:
        worker = get_background_worker()
    except Exception as exc:
        logger.critical(f"Cannot open the job queue ({worker_mode()} mode): {exc}")
        raise
    worker.startup()
    logger.info(f"Worker mode: {worker.mode}; job store: {getattr(worker.store, 'kind', '?')}")

    yield
    logger.info("Shutting down PostVisit AI API: no new jobs claimed; jobs in hand get time to finish...")
    left = worker.shutdown()
    if left:
        logger.warning(f"{len(left)} job(s) unfinished at shutdown; they are resumed after their lease expires.")


app = FastAPI(
    title=settings.PROJECT_NAME,
    description=settings.DESCRIPTION,
    version=settings.VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan
)

# Enable CORS — environment-specific allowed origins
# In production: set CORS_ALLOWED_ORIGINS to a comma-separated list of trusted frontend URLs.
# In development: defaults to localhost for safety.
_raw_origins = os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000,http://localhost:8000,http://127.0.0.1:8000")
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-User-Role", "X-User-Id", "X-Doctor-Name"],
)


_HEALTH_CACHE: dict = {"at": 0.0, "body": None, "code": 200}
HEALTH_CACHE_SECONDS = 5.0
WORKER_STALE_SECONDS = 60.0
QUEUE_SLOW_SECONDS = 300.0


def _health() -> tuple:
    """Every check /health reports (docs/reliability.md, section 4)."""
    from api.auth import is_test_env
    from api.reliability import DISK_WARN_PERCENT, database_check, disk_usage
    from api.repositories.consultation_repository import get_consultation_repository
    from src.llm_breaker import all_breakers
    from src.workflow.job_queue import latest_heartbeat_age
    from src.workflow.job_runner import upload_dir
    from src.workflow.worker import get_background_worker

    storage = getattr(app.state, "storage", None) or {}
    down, problems = [], []
    database = database_check(get_consultation_repository())
    if not database["ok"]:
        down.append("database not answering")

    worker_info, jobs = {"mode": None}, None
    try:
        worker = get_background_worker()
        worker_info = worker.status()
        age = latest_heartbeat_age(worker.store)
        worker_info["last_heartbeat_seconds"] = age
        if age is None:
            # inline: the runner starts with the API; external: no worker has ever reported.
            worker_info["state"] = "starting" if worker.mode == "inline" else "missing"
            if worker.mode == "external":
                down.append("no worker has reported")
        elif age > WORKER_STALE_SECONDS:
            worker_info["state"] = "stale"
            down.append(f"worker heartbeat {age:.0f}s old")
        else:
            worker_info["state"] = "ok"
        jobs = worker.store.stats()
        jobs["lost_jobs"] = len(jobs.get("lost_jobs") or [])  # a count only: /health is public
        if jobs["lost_jobs"]:
            problems.append(f"{jobs['lost_jobs']} job(s) lost (lease expired long ago)")
        oldest = jobs.get("oldest_queued_seconds")
        if oldest and oldest > QUEUE_SLOW_SECONDS:
            problems.append(f"oldest queued job waiting {oldest:.0f}s")
    except Exception as exc:
        worker_info["error"] = str(exc)[:200]
        down.append("job queue not reachable")

    breakers = all_breakers()
    for name, b in breakers.items():
        if b["state"] != "closed":
            problems.append(f"LLM provider {name} circuit {b['state']}")
    try:
        disk = disk_usage(upload_dir())
        if disk["used_percent"] >= DISK_WARN_PERCENT:
            problems.append(f"upload disk {disk['used_percent']}% full")
    except OSError as exc:
        disk = {"error": str(exc)[:200]}
    if not storage.get("ok", True):
        problems.append(f"storage: {storage.get('mode')}")

    state = "down" if down else ("degraded" if problems else "ok")
    body = HealthResponse(
        status=state, service="PostVisit AI API", version=settings.VERSION, storage=storage.get("mode"),
        auth="test-headers-local-only" if is_test_env() else "tokens", database=database, worker=worker_info,
        jobs=jobs, llm_breakers=breakers, disk=disk, problems=(down + problems) or None,
    ).model_dump()
    return body, (status.HTTP_503_SERVICE_UNAVAILABLE if down else status.HTTP_200_OK)


@app.get(
    "/health",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    tags=["System"],
    summary="Service Health Check",
    description=("For an uptime monitor. 503 when the database does not answer or the worker heartbeat is "
                 "over 60 s old; 'degraded' (200) for an open LLM circuit, a nearly full disk, lost or "
                 "slow jobs. Cached for 5 s. Does not load ML models."),
)
def health_check():
    import time as _time
    now = _time.monotonic()
    if _HEALTH_CACHE["body"] is None or now - _HEALTH_CACHE["at"] > HEALTH_CACHE_SECONDS:
        _HEALTH_CACHE["body"], _HEALTH_CACHE["code"] = _health()
        _HEALTH_CACHE["at"] = now
    return JSONResponse(status_code=_HEALTH_CACHE["code"], content=_HEALTH_CACHE["body"])


@app.get(
    "/ready",
    tags=["System"],
    summary="Readiness",
    description="200 when this API process can serve requests: its database answers. Used by the proxy and Docker.",
)
def readiness():
    from api.reliability import database_check
    from api.repositories.consultation_repository import get_consultation_repository
    database = database_check(get_consultation_repository())
    return JSONResponse(status_code=status.HTTP_200_OK if database["ok"] else status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"ready": database["ok"], "database": database})


@app.get(
    "/",
    response_model=RootResponse,
    status_code=status.HTTP_200_OK,
    tags=["System"],
    summary="API Root Information",
    description="Returns high-level metadata, documentation links, and service version."
)
async def root():
    return RootResponse(
        name=settings.PROJECT_NAME,
        description=settings.DESCRIPTION,
        version=settings.VERSION,
        docs="/docs",
        health="/health"
    )


# Include domain routers
app.include_router(consultations_router)
app.include_router(summaries_router)
app.include_router(guidelines_router)
app.include_router(patient_router)
app.include_router(doctor_router)


# Authentication & Session Profile Endpoint
@app.get(
    "/api/v1/auth/me",
    tags=["Authentication"],
    summary="Get Active User Session Profile",
    description=(
        "Returns authenticated session details from a verified Supabase Bearer token. "
        "Requires Authorization: Bearer <token>. "
        "In test environments (APP_ENV=test), returns a test identity when no token is provided."
    )
)
async def get_current_user_profile(
    user: dict = Depends(get_verified_user)
):
    """
    Returns the verified user's identity from their Supabase JWT.
    Does NOT accept ?role= query parameter overrides.
    """
    role = user["role"]
    user_id = user["user_id"]
    email = user.get("email", "")
    is_test = user.get("is_test_identity", False)

    if role in ("doctor", "physician", "clinician", "admin"):
        return {
            "user_id": user_id,
            "name": email or "Authenticated Doctor",
            "role": "doctor",
            "permissions": [
                "consultations:read",
                "consultations:write",
                "summaries:generate",
                "summaries:approve",
                "summaries:amend",
                "guidelines:cross_reference",
                "guidelines:review"
            ],
            "is_test_identity": is_test
        }
    return {
        "user_id": user_id,
        "name": email or "Authenticated Patient",
        "role": "patient",
        "patient_id": user_id,
        "permissions": [
            "summaries:read_approved",
            "patient_portal:access",
            "lab_reports:upload",
            "recovery_plan:track",
            "chat:inquire",
            "voice:record"
        ],
        "is_test_identity": is_test
    }


# Legacy single-page dashboard UI. The Next.js app in postvisit-frontend/ is the
# primary frontend; this static dashboard stays mounted at /app and /static for
# backward compatibility with existing links and tests.
STATIC_DIR = PROJECT_ROOT / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/app", response_class=FileResponse, tags=["Dashboard"], include_in_schema=False)
    @app.get("/dashboard", response_class=FileResponse, tags=["Dashboard"], include_in_schema=False)
    async def serve_dashboard():
        index_file = STATIC_DIR / "index.html"
        return FileResponse(str(index_file))


# Custom global exception handlers for standardized error schema
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    code_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        413: "FILE_TOO_LARGE",
        415: "UNSUPPORTED_MEDIA_TYPE",
        500: "INTERNAL_SERVER_ERROR"
    }
    error_code = code_map.get(exc.status_code, "HTTP_ERROR")
    if isinstance(exc.detail, dict):
        error_code = exc.detail.get("code", error_code)
        msg = exc.detail.get("message", str(exc.detail))
    else:
        msg = str(exc.detail)

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": error_code,
                "message": msg
            },
            "detail": exc.detail
        }
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "error": {
                "code": "VALIDATION_ERROR",
                "message": "Invalid request parameters or payload format."
            }
        }
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception during request processing: {str(exc)}", exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "error": {
                "code": "INTERNAL_SERVER_ERROR",
                "message": "An unexpected error occurred while processing the request."
            }
        }
    )
