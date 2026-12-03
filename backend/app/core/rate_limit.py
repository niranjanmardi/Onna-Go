import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque
from typing import Deque, Optional

from fastapi import HTTPException, Request, status

from backend.app.core.config import settings


class SlidingWindowRateLimiter:
    """Thread-safe, memory-bounded sliding-window rate limiter for authentication endpoints."""

    def __init__(self, max_buckets: int = 10000) -> None:
        self._lock = threading.Lock()
        self._max_buckets = max(100, max_buckets)
        self._buckets: OrderedDict[str, Deque[float]] = OrderedDict()

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()

    def _evict_if_needed(self, now: float, max_window_seconds: int) -> None:
        if len(self._buckets) < self._max_buckets:
            return
        cutoff = now - max_window_seconds
        stale_keys = [
            key for key, q in self._buckets.items()
            if not q or q[-1] <= cutoff
        ]
        for key in stale_keys:
            self._buckets.pop(key, None)
        while len(self._buckets) >= self._max_buckets:
            self._buckets.popitem(last=False)

    def check(self, key: str, max_requests: int, window_seconds: int) -> None:
        if not settings.RATE_LIMIT_ENABLED:
            return
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            q = self._buckets.get(key)
            if q is None:
                self._evict_if_needed(now, window_seconds)
                q = deque()
                self._buckets[key] = q
            else:
                self._buckets.move_to_end(key)

            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= max_requests:
                retry_after = max(1, math.ceil(q[0] + window_seconds - now))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests. Please wait a moment before trying again.",
                    headers={"Retry-After": str(retry_after)},
                )
            q.append(now)


rate_limiter = SlidingWindowRateLimiter()


def _parse_valid_ip(candidate: str) -> Optional[str]:
    clean = (candidate or "").strip()
    if not clean:
        return None
    try:
        return str(ipaddress.ip_address(clean))
    except ValueError:
        return None


def get_client_ip(request: Request) -> str:
    """
    Extract client IP without trusting spoofable client-supplied forwarded headers.
    - When behind a trusted reverse proxy (e.g., Render), reads the rightmost proxy-appended hop
      in X-Forwarded-For according to TRUSTED_PROXY_HOPS.
    - Otherwise uses the direct socket peer address (request.client.host).
    """
    if settings.should_trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            parts = [p.strip() for p in forwarded.split(",") if p.strip()]
            hops = max(1, int(settings.TRUSTED_PROXY_HOPS or 1))
            if parts:
                idx = max(0, len(parts) - hops)
                parsed = _parse_valid_ip(parts[idx])
                if parsed:
                    return parsed

    if request.client and request.client.host:
        parsed_peer = _parse_valid_ip(request.client.host)
        return parsed_peer or request.client.host
    return "unknown"


def enforce_rate_limit(
    request: Request,
    bucket: str,
    max_requests: int,
    window_seconds: int,
    extra_key: Optional[str] = None,
) -> None:
    ip = get_client_ip(request)
    composite_key = f"{bucket}:{ip}:{extra_key}" if extra_key else f"{bucket}:{ip}"
    rate_limiter.check(composite_key, max_requests=max_requests, window_seconds=window_seconds)
