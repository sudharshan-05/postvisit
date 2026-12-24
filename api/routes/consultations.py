"""
PostVisit AI - Consultation Processing & Persistence Endpoints
Exposes REST endpoints for asynchronous background processing, consultation retrieval,
workflow observability history, and physician review sign-offs.
"""

import os
import shutil
import logging
import tempfile
from pathlib import Path
from typing import Optional, Union

from pydantic import ValidationError as PydanticValidationError
from fastapi import APIRouter, UploadFile, File, Form, Depends, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from api.config import Settings, get_settings
from api.schemas.consultation import (
    ConsultationResponse,
    ConsultationDetailResponse,
    ConsultationListResponse,
    ErrorResponse
)
from api.schemas.workflow import (
    WorkflowEnqueueResponse,
    ConsultationWorkflowStatusResponse,
    WorkflowHistoryResponse,
    DoctorReviewRequest,
    DoctorReviewResponse
)
from api.services.consultation_service import (
    ConsultationService,
    UnresolvedSafetyFlags,
    get_consultation_service
)

from api.auth import get_verified_user, require_doctor
from api.reliability import disk_full, upload_limiter
from src.workflow.job_runner import upload_dir
from src import live_transcription as live

logger = logging.getLogger("postvisit.routes.consultations")

SUPPORTED_LANGUAGES = {"ta", "en"}

# Every consultation route is clinician-only: upload, read, transcript edits, sign-off.
router = APIRouter(
    prefix="/api/v1/consultations",
    tags=["Consultations"],
    dependencies=[Depends(require_doctor)],
)


# ---------------------------------------------------------------- live recording
# The consultation is transcribed while it is recorded (src/live_transcription.py), so
# the record is ready seconds after the doctor stops instead of minutes.

LIVE_MEDIA_TYPES = {".webm": "audio/webm", ".ogg": "audio/ogg", ".mp4": "audio/mp4",
                    ".m4a": "audio/mp4", ".wav": "audio/wav"}


def _live_error(exc: "live.LiveError") -> JSONResponse:
    return JSONResponse(status_code=exc.status,
                        content={"error": {"code": exc.code, "message": exc.message, **exc.extra}})


def _owner(user: dict) -> str:
    return str(user.get("user_id") or "anonymous")


class LiveFinishRequest(BaseModel):
    last_seq: int = Field(..., ge=-1, description="Number of the last piece sent (pieces count from 0).")


@router.post("/live", summary="Start a live recording (transcribed while it is recorded)")
async def start_live_recording(
    language: str = Form(default="ta"),
    patient_id: Optional[str] = Form(default=None),
    extension: str = Form(default=".webm", description="Container the browser records in: .webm, .ogg or .mp4"),
    settings: Settings = Depends(get_settings),
    user: dict = Depends(get_verified_user),
):
    allowed, wait_seconds = upload_limiter.check(_owner(user))
    if not allowed:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, headers={"Retry-After": str(wait_seconds)},
            content={"error": {"code": "TOO_MANY_UPLOADS",
                               "message": f"Too many uploads in the last minute. Try again in {wait_seconds} s."}})
    language = (language or "ta").strip().lower()
    if language not in SUPPORTED_LANGUAGES:
        return JSONResponse(status_code=400, content={"error": {
            "code": "UNSUPPORTED_LANGUAGE", "message": "language must be 'ta' (Tamil) or 'en' (English)."}})
    if disk_full(upload_dir(), needed_bytes=settings.max_upload_size_bytes):
        return JSONResponse(status_code=507, content={"error": {
            "code": "INSUFFICIENT_STORAGE", "message": "The server is out of disk space for uploads. Please try again later."}})
    try:
        meta = live.create_session(_owner(user), language, (patient_id or "").strip() or None, extension)
    except live.LiveError as exc:
        return _live_error(exc)
    return {"session_id": meta["session_id"], "next_seq": 0, "window_seconds": live.window_seconds(),
            "language": language}


@router.post("/live/{session_id}/chunk", summary="Add the next piece of a live recording")
async def add_live_chunk(
    session_id: str,
    request: Request,
    seq: int = Query(..., ge=0, description="Piece number, from 0, in recording order"),
    settings: Settings = Depends(get_settings),
    user: dict = Depends(get_verified_user),
):
    declared = int(request.headers.get("content-length") or 0)
    if declared > live.MAX_CHUNK_BYTES:
        return JSONResponse(status_code=413, content={"error": {
            "code": "CHUNK_TOO_LARGE", "message": "A piece may be at most 8 MB."}})
    data = await request.body()
    try:
        return live.append_chunk(session_id, _owner(user), seq, data, settings.max_upload_size_bytes)
    except live.LiveError as exc:
        return _live_error(exc)


@router.get("/live/{session_id}", summary="Live transcript so far")
async def get_live_recording(session_id: str, user: dict = Depends(get_verified_user)):
    try:
        return live.session_status(session_id, _owner(user))
    except live.LiveError as exc:
        return _live_error(exc)


@router.post("/live/{session_id}/finish", response_model=WorkflowEnqueueResponse,
             summary="Stop a live recording and queue the consultation")
async def finish_live_recording(
    session_id: str,
    body: LiveFinishRequest,
    consultation_service: ConsultationService = Depends(get_consultation_service),
    user: dict = Depends(get_verified_user),
):
    try:
        res = live.finish_session(session_id, _owner(user), body.last_seq)
    except live.LiveError as exc:
        return _live_error(exc)
    meta = res["meta"]
    ext = Path(res["media_path"]).suffix
    try:
        return consultation_service.start_background_workflow(
            local_temp_file_path=res["media_path"],
            original_filename=f"live_recording{ext}",
            media_type=LIVE_MEDIA_TYPES.get(ext, "application/octet-stream"),
            language=meta["language"],
            patient_id=meta.get("patient_id"),
            live_transcript_path=res["live_transcript_path"],
        )
    except Exception as exc:
        logger.error(f"Live recording {session_id}: could not queue the consultation: {exc}", exc_info=True)
        shutil.rmtree(Path(res["media_path"]).parent, ignore_errors=True)
        return JSONResponse(status_code=500, content={"error": {
            "code": "INTERNAL_SERVER_ERROR", "message": "The recording could not be queued. Please upload it instead."}})


@router.delete("/live/{session_id}", summary="Discard a live recording")
async def cancel_live_recording(session_id: str, user: dict = Depends(get_verified_user)):
    try:
        live.cancel_session(session_id, _owner(user))
    except live.LiveError as exc:
        return _live_error(exc)
    return {"session_id": session_id, "status": "cancelled"}


@router.post(
    "/process",
    response_model=Union[WorkflowEnqueueResponse, ConsultationResponse],
    status_code=status.HTTP_200_OK,
    summary="Process Consultation Media (Async Background Execution)",
    description=(
        "Upload an audio or video consultation file (WAV, MP3, MP4, M4A, FLAC, OGG). "
        "By default (Stage 3), creates a consultation and workflow job in Supabase, "
        "dispatches the clinical pipeline to the background worker, and returns immediately "
        "with consultation_id and status='queued'. "
        "Set ?sync=true to run synchronously (Stage 2 backwards compatibility)."
    ),
    responses={
        200: {
            "description": "Consultation successfully queued or completed synchronously."
        },
        400: {
            "model": ErrorResponse,
            "description": "Bad Request (e.g. empty file or missing filename)."
        },
        413: {
            "model": ErrorResponse,
            "description": "Payload Too Large (file exceeds MAX_UPLOAD_SIZE_MB)."
        },
        415: {
            "model": ErrorResponse,
            "description": "Unsupported Media Type (unsupported container extension)."
        },
        500: {
            "model": ErrorResponse,
            "description": "Internal Server Error or Processing Failure."
        }
    }
)
async def process_consultation(
    file: UploadFile = File(
        ...,
        description="Audio or video file (supported: WAV, MP3, MP4, M4A, FLAC, OGG)"
    ),
    sync: bool = Query(
        default=False,
        description="Set True to block synchronously until processing completes (Stage 2 legacy)"
    ),
    language: str = Form(
        default="ta",
        description="Spoken language of the consultation: 'ta' (Tamil, IndicConformer) or 'en' (English, Whisper)"
    ),
    patient_id: Optional[str] = Form(
        default=None,
        description="Patient this consultation belongs to; the patient portal shows it only to this patient"
    ),
    settings: Settings = Depends(get_settings),
    consultation_service: ConsultationService = Depends(get_consultation_service),
    user: dict = Depends(get_verified_user),
):
    # At most UPLOADS_PER_MINUTE uploads per user (docs/reliability.md, section 3.6).
    allowed, wait_seconds = upload_limiter.check(str(user.get("user_id") or "anonymous"))
    if not allowed:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, headers={"Retry-After": str(wait_seconds)},
            content={"error": {"code": "TOO_MANY_UPLOADS",
                               "message": f"Too many uploads in the last minute. Try again in {wait_seconds} s."}})
    language = (language or "ta").strip().lower()
    if language not in SUPPORTED_LANGUAGES:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "UNSUPPORTED_LANGUAGE",
                               "message": "language must be 'ta' (Tamil) or 'en' (English)."}}
        )
    patient_id = (patient_id or "").strip() or None

    original_filename = file.filename or ""
    if not original_filename.strip():
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": {
                    "code": "INVALID_FILENAME",
                    "message": "A valid filename must be provided."
                }
            }
        )

    # Validate file extension
    file_ext = Path(original_filename).suffix.lower()
    if file_ext not in settings.ALLOWED_EXTENSIONS:
        return JSONResponse(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            content={
                "error": {
                    "code": "UNSUPPORTED_FILE_TYPE",
                    "message": "Unsupported file type. Supported formats: WAV, MP3, MP4, M4A, FLAC, OGG, WEBM, AAC."
                }
            }
        )

    # Refuse before writing when the upload disk is nearly full (section 6: disk full -> 507).
    full = disk_full(upload_dir(), needed_bytes=settings.max_upload_size_bytes)
    if full:
        logger.error(f"Upload refused: disk {full['used_percent']}% full, {full['free_mb']} MB free at {full['path']}")
        return JSONResponse(
            status_code=507,
            content={"error": {"code": "INSUFFICIENT_STORAGE",
                               "message": "The server is out of disk space for uploads. Please try again later."}})

    # The upload waits here for the worker: UPLOAD_DIR is a volume shared with the worker container.
    temp_dir = tempfile.mkdtemp(prefix="postvisit_upload_", dir=str(upload_dir()))
    temp_file_path = Path(temp_dir) / f"upload{file_ext}"
    queued = False

    try:
        total_bytes = 0
        max_bytes = settings.max_upload_size_bytes

        with open(temp_file_path, "wb") as buffer:
            while chunk := await file.read(1024 * 1024):  # 1MB chunks
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    return JSONResponse(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        content={
                            "error": {
                                "code": "FILE_TOO_LARGE",
                                "message": f"File size exceeds maximum allowed limit of {settings.MAX_UPLOAD_SIZE_MB} MB."
                            }
                        }
                    )
                buffer.write(chunk)

        if total_bytes == 0:
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={
                    "error": {
                        "code": "EMPTY_FILE",
                        "message": "Uploaded file is empty (0 bytes)."
                    }
                }
            )

        media_type = file.content_type or "application/octet-stream"

        # Check synchronous execution flag
        if sync:
            logger.info(f"Executing synchronous processing for [{original_filename}]")
            result = consultation_service.process_consultation(
                local_temp_file_path=str(temp_file_path),
                original_filename=original_filename,
                media_type=media_type,
                language=language,
                patient_id=patient_id
            )
            return result

        # Stage 3: Asynchronous background processing (returns immediately)
        enqueue_res = consultation_service.start_background_workflow(
            local_temp_file_path=str(temp_file_path),
            original_filename=original_filename,
            media_type=media_type,
            language=language,
            patient_id=patient_id
        )
        queued = True  # the worker deletes the file when the job is finished
        return enqueue_res

    except (ValueError, RuntimeError) as e:
        err_msg = str(e)
        logger.error(f"Audio/pipeline processing failure: {err_msg}", exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "AUDIO_PROCESSING_FAILED",
                    "message": "Unable to process the uploaded audio."
                }
            }
        )
    except Exception as e:
        logger.error(f"Unexpected internal server error: {str(e)}", exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": {
                    "code": "INTERNAL_SERVER_ERROR",
                    "message": "An unexpected error occurred while processing the consultation."
                }
            }
        )
    finally:
        # A queued upload belongs to the worker, which deletes it when the job is finished.
        # Anything else (sync processing, a refused or failed upload) is deleted now: before,
        # a refused async upload (too large, empty) stayed on disk.
        if not queued:
            try:
                if temp_file_path.exists():
                    temp_file_path.unlink(missing_ok=True)
                if Path(temp_dir).exists():
                    shutil.rmtree(temp_dir, ignore_errors=True)
            except Exception as cleanup_err:
                logger.warning(f"Error cleaning up temporary directory: {cleanup_err}")


@router.get(
    "/{consultation_id}",
    response_model=ConsultationWorkflowStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve Consultation Status and Clinical Record",
    description="Retrieves persisted consultation details, active workflow step, doctor review flag, and medical data.",
    responses={
        200: {
            "model": ConsultationWorkflowStatusResponse,
            "description": "Consultation details successfully retrieved."
        },
        404: {
            "model": ErrorResponse,
            "description": "Consultation record not found."
        }
    }
)
async def get_consultation(
    consultation_id: str,
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    record = consultation_service.get_consultation(consultation_id)
    if not record:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error": {
                    "code": "CONSULTATION_NOT_FOUND",
                    "message": f"Consultation with ID '{consultation_id}' was not found."
                }
            }
        )
    return record


@router.get(
    "/{consultation_id}/workflow",
    response_model=WorkflowHistoryResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve Workflow Observability History",
    description="Returns complete workflow step execution audit logs, agent runs, retry counts, errors, and timestamps.",
    responses={
        200: {
            "model": WorkflowHistoryResponse,
            "description": "Workflow execution history successfully retrieved."
        },
        404: {
            "model": ErrorResponse,
            "description": "Workflow history for the specified consultation was not found."
        }
    }
)
async def get_workflow_history(
    consultation_id: str,
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    history = consultation_service.get_workflow_history(consultation_id)
    if not history:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error": {
                    "code": "WORKFLOW_NOT_FOUND",
                    "message": f"Workflow history for consultation '{consultation_id}' was not found."
                }
            }
        )
    return history


@router.get(
    "/{consultation_id}/progress",
    status_code=status.HTTP_200_OK,
    summary="Get Real-Time Workflow Progress for UI",
    description="Returns authoritative workflow step states, elapsed time, and genuine completion status for processing screen."
)
async def get_consultation_progress_endpoint(
    consultation_id: str,
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    progress = consultation_service.get_consultation_progress(consultation_id)
    if not progress:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error": {
                    "code": "CONSULTATION_NOT_FOUND",
                    "message": f"Consultation '{consultation_id}' was not found."
                }
            }
        )
    return progress


@router.post(
    "/{consultation_id}/review",
    response_model=DoctorReviewResponse,
    status_code=status.HTTP_200_OK,
    summary="Submit Physician Review & Sign-Off",
    description="Physician approves or amends the clinical record, transitioning state from PENDING_DOCTOR_REVIEW to COMPLETED.",
    responses={
        200: {
            "model": DoctorReviewResponse,
            "description": "Physician sign-off recorded successfully."
        },
        400: {
            "model": ErrorResponse,
            "description": "Failed to submit review."
        },
        404: {
            "model": ErrorResponse,
            "description": "Consultation record not found."
        }
    }
)
async def submit_doctor_review(
    consultation_id: str,
    payload: DoctorReviewRequest,
    doctor: dict = Depends(require_doctor),
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    try:
        result = consultation_service.review_consultation(
            consultation_id=consultation_id,
            # Signer comes from the verified token, never from the request body.
            doctor_name=doctor.get("doctor_name") or doctor["user_id"],
            decision=payload.decision,
            notes=payload.notes,
            corrected_medical_record=payload.corrected_medical_record,
            confirmed_unsupported_item_ids=payload.confirmed_unsupported_item_ids
        )
        return result
    except UnresolvedSafetyFlags as uf:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"error": {"code": "UNSUPPORTED_ITEMS_UNRESOLVED", "message": str(uf),
                               "unsupported_items": uf.flags, "transcript_checks": uf.transcript_checks}}
        )
    except PydanticValidationError:
        # A response-model bug is a server error, not 'not found' / 'bad request'.
        raise
    except ValueError as ve:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error": {"code": "REVIEW_SUBMISSION_FAILED", "message": str(ve)}}
        )


@router.get(
    "",
    response_model=ConsultationListResponse,
    status_code=status.HTTP_200_OK,
    summary="List Consultations",
    description="Returns a paginated list of consultations ordered from most recent to oldest.",
    responses={
        200: {
            "model": ConsultationListResponse,
            "description": "List of consultations."
        }
    }
)
async def list_consultations(
    limit: int = Query(default=50, ge=1, le=100, description="Maximum items to return"),
    offset: int = Query(default=0, ge=0, description="Offset for pagination"),
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    return consultation_service.list_consultations(limit=limit, offset=offset)


@router.put(
    "/{consultation_id}/transcript",
    status_code=status.HTTP_200_OK,
    summary="Update Consultation Transcript"
)
async def update_transcript_route(
    consultation_id: str,
    payload: dict,
    consultation_service: ConsultationService = Depends(get_consultation_service)
):
    repo = consultation_service.repository
    c = repo.get_by_id(consultation_id)
    if not c:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": {"code": "NOT_FOUND", "message": f"Consultation '{consultation_id}' not found."}}
        )
    from datetime import datetime, timezone
    updates = {
        "is_transcript_edited": True,
        "transcript_edited_at": datetime.now(timezone.utc).isoformat(),
    }
    if "transcript" in payload:
        updates["transcript"] = payload["transcript"]
    if "diarized_transcript" in payload:
        updates["diarized_transcript"] = payload["diarized_transcript"]
    repo.update(consultation_id, updates)
    return {"consultation_id": consultation_id, "status": "updated", "is_transcript_edited": True}

