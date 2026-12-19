from __future__ import annotations

import threading
import time


class TokenBucketRateLimiter:
    """Small in-process token bucket keyed by API key (or client IP when unauthenticated).

    This protects a single API process from accidental floods and brute-force key probing. A
    multi-replica deployment should replace it with a shared Redis/API-gateway limiter.
    """

    def __init__(self, per_minute: int) -> None:
        self.capacity = max(0, per_minute)
        self.rate_per_second = self.capacity / 60.0
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds). ``per_minute=0`` disables limiting."""
        if self.capacity <= 0:
            return True, 0.0
        current = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), current))
            tokens = min(float(self.capacity), tokens + max(0.0, current - last) * self.rate_per_second)
            if tokens < 1.0:
                retry_after = (1.0 - tokens) / self.rate_per_second if self.rate_per_second else 60.0
                self._buckets[key] = (tokens, current)
                return False, retry_after
            tokens -= 1.0
            self._buckets[key] = (tokens, current)
            if len(self._buckets) > 10_000:
                cutoff = current - 3600.0
                self._buckets = {
                    k: (t, ts) for k, (t, ts) in self._buckets.items() if ts >= cutoff or k == key
                }
            return True, 0.0
