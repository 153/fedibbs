"""Counting failed attempts (wrong passwords), in memory.

fedibbs runs as a single process, so a dict is enough; counts start over when the server restarts.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque


class FailureLimiter:
    """Allows at most `limit` failures per key within `window` seconds."""

    def __init__(self, limit: int, window: float):
        self.limit = limit
        self.window = window
        self._failures: dict[tuple, deque[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key: tuple, now: float) -> deque[float]:
        q = self._failures.get(key)
        if q is None:
            return deque()
        while q and q[0] <= now - self.window:
            q.popleft()
        if not q:
            del self._failures[key]
        return q

    def retry_after(self, key: tuple) -> int:
        """Seconds until another attempt is allowed; 0 if one is allowed now."""
        now = time.monotonic()
        with self._lock:
            q = self._recent(key, now)
            if len(q) < self.limit:
                return 0
            return max(1, math.ceil(q[0] + self.window - now))

    def fail(self, key: tuple) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._failures) > 100_000:  # don't grow without bound under a flood of keys
                for k in list(self._failures):
                    self._recent(k, now)
            self._failures.setdefault(key, deque()).append(now)

    def clear(self, key: tuple | None = None) -> None:
        with self._lock:
            if key is None:
                self._failures.clear()
            else:
                self._failures.pop(key, None)


WINDOW = 15 * 60
# Guessing one account's password from one address.
account_failures = FailureLimiter(limit=5, window=WINDOW)
# Guessing many accounts' passwords from one address.
address_failures = FailureLimiter(limit=20, window=WINDOW)

# Opening forums from the discover page that this server hasn't fetched yet (each one fetches the
# forum and its recent threads from its server). Per address when logged out, per account when in.
discover_fetches_anon = FailureLimiter(limit=10, window=60 * 60)
discover_fetches_user = FailureLimiter(limit=60, window=60 * 60)


def wait_message(seconds: int) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    return f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}."
