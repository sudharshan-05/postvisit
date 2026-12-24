"""
Pytest configuration for PostVisit AI tests.
Ensures project root is added to sys.path and sandbox test environment is initialized.
"""

import os
import sys
from pathlib import Path

# Enforce test/sandbox environment for all automated test runs
os.environ["APP_ENV"] = "test"
os.environ.setdefault("SUPABASE_JWT_SECRET", "postvisit-sandbox-secret-key-32-chars-long-test-only")

# Keep tests offline: force repositories to use their in-memory fallback.
# api/config.py calls load_dotenv() without override, so these empty values win
# over any live Supabase credentials in the developer's .env file.
os.environ["SUPABASE_URL"] = ""
os.environ["SUPABASE_SERVICE_ROLE_KEY"] = ""
# The suite uploads many files a minute as one test doctor; the per-user upload limit
# (api/reliability.py) has its own tests with their own limiter.
os.environ.setdefault("UPLOADS_PER_MINUTE", "100000")
# The patient chat's language model is replaced by fakes in its tests; elsewhere the chat
# uses its fixed answers, so the suite never calls a real provider.
os.environ.setdefault("PATIENT_CHAT_LLM", "off")
# No background live-transcription thread in tests (tests drive LiveTranscriber directly),
# and no speech models loaded at startup.
os.environ.setdefault("LIVE_TRANSCRIPTION", "off")
os.environ.setdefault("PRELOAD_MODELS", "off")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
