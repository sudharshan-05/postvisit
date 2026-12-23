"""
PostVisit AI - API-side reliability helpers (docs/reliability.md, sections 3.6, 3.7, 6).

- Upload rate limit per user (sliding window, in process memory; one API process per host).
- Disk space check before an upload is accepted (507 when nearly full).
- /health and /ready checks.
"""

import os
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Tuple

UPLOADS_PER_MINUTE = int(os.getenv("UPLOADS_PER_MINUTE", "10") or 10)
# Refuse uploads when the upload disk is this full; warn in /health from DISK_WARN_PERCENT.
DISK_REFUSE_PERCENT = float(os.getenv("DISK_REFUSE_PERCENT", "95") or 95)
DISK_WARN_PERCENT = float(os.getenv("DISK_WARN_PERCENT", "80") or 80)


class RateLimiter:
    """At most `limit` events per `window` seconds per key."""

    def __init__(self, limit: int = UPLOADS_PER_MINUTE, window: float = 60.0, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._events: Dict[str, Deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, key: str) -> Tuple[bool, int]:
        """(allowed, seconds to wait). An allowed call is counted."""
        now = self.clock()
        with self._lock:
            q = self._events.setdefault(key, deque())
            while q and now - q[0] >= self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False, max(1, int(self.window - (now - q[0])) + 1)
            q.append(now)
            return True, 0


upload_limiter = RateLimiter()


def disk_usage(path: Path) -> Dict[str, Any]:
    usage = shutil.disk_usage(str(path))
    used = 100.0 * (usage.total - usage.free) / usage.total if usage.total else 0.0
    return {"path": str(path), "used_percent": round(used, 1), "free_mb": usage.free // (1024 * 1024)}


def disk_full(path: Path, needed_bytes: int = 0) -> Optional[Dict[str, Any]]:
    """Disk usage details if an upload should be refused, else None."""
    usage = shutil.disk_usage(str(path))
    after = 100.0 * (usage.total - usage.free + needed_bytes) / usage.total if usage.total else 0.0
    if after >= DISK_REFUSE_PERCENT or usage.free < needed_bytes:
        return disk_usage(path)
    return None


def database_check(repo) -> Dict[str, Any]:
    """Can the API read its database? In-memory mode always can."""
    if not getattr(repo, "is_connected", False):
        return {"ok": True, "mode": "in_memory"}
    t0 = time.perf_counter()
    try:
        repo.client.table("consultations").select("id").limit(1).execute()
        return {"ok": True, "mode": "supabase", "ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as exc:
        return {"ok": False, "mode": "supabase", "error": str(exc)[:200]}
