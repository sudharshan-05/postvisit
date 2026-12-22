"""
Startup storage check.

Found in Step C: with an unreachable Supabase project the API still logged
"Supabase connected", silently kept records in memory (lost on restart), and only
failed at media upload. In production that must stop the service at startup.

Policy (APP_ENV=production):
- Supabase configured and reachable  -> start, mode "supabase".
- Supabase configured but unreachable -> refuse to start.
- Supabase not configured             -> refuse to start, unless
  ALLOW_IN_MEMORY_STORAGE=1 is set on purpose (demo or measurement runs).
In test/development the result is logged, never enforced.
"""

import logging
import os
from typing import Any, Dict

logger = logging.getLogger("postvisit.storage")


class StorageUnavailable(RuntimeError):
    pass


def check_storage() -> Dict[str, Any]:
    from api.repositories.consultation_repository import get_consultation_repository

    repo = get_consultation_repository()
    configured = bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY"))
    if not configured:
        return {"mode": "in_memory", "ok": False, "configured": False,
                "detail": "Supabase is not configured: records are kept in memory and lost on restart."}
    result = repo.test_connection()
    ok = bool(result.get("connected"))
    return {"mode": "supabase" if ok else "unreachable", "ok": ok, "configured": True,
            "detail": result}


def enforce_storage_policy() -> Dict[str, Any]:
    status = check_storage()
    production = os.getenv("APP_ENV", "production").lower() not in ("test", "testing", "development", "dev")
    allow_memory = os.getenv("ALLOW_IN_MEMORY_STORAGE") == "1"

    if status["ok"]:
        logger.info("Storage: Supabase reachable (database and media bucket).")
    elif status["configured"]:
        logger.error(f"Storage: Supabase is configured but NOT reachable: {status['detail']}")
        if production:
            raise StorageUnavailable(
                "Supabase is configured but unreachable; refusing to start in production. "
                "Fix SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY or the network.")
    else:
        if production and not allow_memory:
            raise StorageUnavailable(
                "No Supabase configured; refusing to start in production with in-memory storage. "
                "Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, or ALLOW_IN_MEMORY_STORAGE=1 for a demo.")
        logger.warning(f"Storage: {status['detail']}")
    return status
