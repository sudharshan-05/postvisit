# PostVisit AI - one image for the API and the worker (docs/reliability.md).
#   api:    uvicorn api.main:app            (WORKER_MODE=external: queues jobs only)
#   worker: python -m src.workflow.worker_main
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/data/hf-cache \
    UPLOAD_DIR=/data/uploads \
    HEARTBEAT_FILE=/tmp/postvisit_worker_heartbeat

RUN apt-get update \
    && apt-get install -y --no-install-recommends libsndfile1 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY api ./api
COPY src ./src
COPY static ./static

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data/uploads /data/hf-cache \
    && chown -R app:app /data /app
USER app

EXPOSE 8000
# Stop signal is SIGTERM; uvicorn gets 30 s to finish open requests.
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
