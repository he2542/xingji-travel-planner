import math
import time
from collections import deque
from threading import Lock


class RateLimiter:
    def __init__(self):
        self._buckets: dict[tuple[str, str, int], deque[float]] = {}
        self._next_cleanup = 0.0
        self._lock = Lock()

    def check(self, bucket: str, key: str, limit: int, window_seconds: int = 60) -> tuple[bool, int]:
        with self._lock:
            now = time.monotonic()
            if len(self._buckets) >= 4096 and now >= self._next_cleanup:
                self._buckets = {k: q for k, q in self._buckets.items() if q[-1] + k[2] > now}
                self._next_cleanup = now + 1
            index = (bucket, key, window_seconds)
            if limit <= 0:
                return False, max(1, window_seconds)
            if index not in self._buckets and len(self._buckets) >= 16384:
                return False, 1
            times = self._buckets.setdefault(index, deque())
            while times and times[0] <= now - window_seconds:
                times.popleft()
            if len(times) >= limit:
                return False, max(1, math.ceil(times[0] + window_seconds - now))
            times.append(now)
            return True, 0


class SSEGuard:
    def __init__(self):
        self._active: dict[str, int] = {}
        self._lock = Lock()

    def acquire(self, key: str, limit: int) -> bool:
        with self._lock:
            count = self._active.get(key, 0)
            if count >= limit:
                return False
            self._active[key] = count + 1
            return True

    def release(self, key: str):
        with self._lock:
            if self._active.get(key, 0) <= 1:
                self._active.pop(key, None)
            else:
                self._active[key] -= 1


def client_ip(request, trust_proxy_headers: bool) -> str:
    if trust_proxy_headers:
        for header in ('x-real-ip', 'x-forwarded-for'):
            address = request.headers.get(header, '').split(',', 1)[0].strip()
            if address:
                return address
    return request.client.host if request.client else 'unknown'
