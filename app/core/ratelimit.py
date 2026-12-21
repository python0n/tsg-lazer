"""Tiny in-memory sliding-window rate limiter (single-process).

Usage:
    from app.core.ratelimit import allow
    if not allow(f"login:{ip}", limit=10, window=300):
        raise HTTPException(429, ...)

Not distributed (per-process dict) — fine for a single uvicorn/container.
"""

import threading
import time

_lock = threading.Lock()
_hits: dict[str, list[float]] = {}


def allow(key: str, limit: int, window: float) -> bool:
    """Record a hit for `key`; return False if over `limit` per `window` seconds."""
    now = time.monotonic()
    with _lock:
        hits = _hits.setdefault(key, [])
        cutoff = now - window
        while hits and hits[0] < cutoff:
            hits.pop(0)
        if len(hits) >= limit:
            return False
        hits.append(now)
        return True


def client_ip(request) -> str:
    """Best-effort client IP: nginx sets X-Real-IP; fall back to socket peer."""
    return request.headers.get("x-real-ip") or (
        request.client.host if request.client else "unknown"
    )
