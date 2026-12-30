"""Thread-safe, process-local login attempt limiter."""

import threading
import time
from collections import deque


class LoginLimiter:
    def __init__(self, max_attempts=5, window_seconds=60, max_keys=1024):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self.attempts = {}
        self.lock = threading.Lock()

    def _prune_bucket(self, bucket, now):
        while bucket and now - bucket[0] >= self.window_seconds:
            bucket.popleft()

    def _prune_all(self, now):
        for key in list(self.attempts):
            bucket = self.attempts[key]
            self._prune_bucket(bucket, now)
            if not bucket:
                del self.attempts[key]

    def reset(self, key="default"):
        if not isinstance(key, str):
            key = str(key)
        key = key[:128]
        with self.lock:
            self.attempts.pop(key, None)

    def allow(self, key="default"):
        """Reserve an attempt for one client key, or reject when its window is full."""
        if not isinstance(key, str):
            key = str(key)
        key = key[:128]
        with self.lock:
            now = time.monotonic()
            bucket = self.attempts.get(key)
            if bucket is not None:
                self._prune_bucket(bucket, now)
                if not bucket:
                    del self.attempts[key]
                    bucket = None
            if bucket is not None and len(bucket) >= self.max_attempts:
                return False
            if bucket is None:
                if len(self.attempts) >= self.max_keys:
                    self._prune_all(now)
                if len(self.attempts) >= self.max_keys:
                    self.attempts.pop(next(iter(self.attempts)), None)
                bucket = deque()
                self.attempts[key] = bucket
            bucket.append(now)
            return True
