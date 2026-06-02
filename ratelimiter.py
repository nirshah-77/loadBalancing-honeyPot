# ratelimiter.py
# Tracks per-client request rate and answers "is this client under the limit right now?"
# Pure accounting — no routing decisions, no HTTP. That belongs to the classifier.
import time
from abc import ABC, abstractmethod


class RateLimiter(ABC):
    """Interface every rate-limiting algorithm implements."""

    @abstractmethod
    def allow(self, client_id: str) -> bool:
        """Return True if the client is under the limit, False if over."""
        ...


class FixedWindow(RateLimiter):
    """
    Counts requests per fixed clock-aligned window (e.g. each 10s block).
    Simple, tiny memory — but has the boundary-burst flaw (see Stage 2 guide section 6).
    """

    def __init__(self, max_requests: int, window_seconds: int) -> None:
        self.max = max_requests
        self.window = window_seconds
        self.counters: dict[str, dict] = {}  # client_id -> {"window": int, "count": int}

    def allow(self, client_id: str) -> bool:
        now = time.time()
        current_window = int(now // self.window)  # which clock-aligned window we're in
        entry = self.counters.get(client_id)
        if entry is None or entry["window"] != current_window:
            entry = {"window": current_window, "count": 0}
            self.counters[client_id] = entry
        entry["count"] += 1
        return entry["count"] <= self.max


class TokenBucket(RateLimiter):
    """
    Each client has a bucket of tokens that refills at a steady rate; each request spends one.
    Allows short bursts (up to capacity) but caps the sustained rate at refill_rate.
    Constant memory per client (just tokens + last-seen time).
    """

    def __init__(self, capacity: int, refill_rate: float) -> None:
        self.capacity = capacity
        self.refill_rate = refill_rate  # tokens per second
        self.buckets: dict[str, dict] = {}  # client_id -> {"tokens": float, "last": float}

    def allow(self, client_id: str) -> bool:
        now = time.time()
        b = self.buckets.get(client_id)
        if b is None:
            b = {"tokens": float(self.capacity), "last": now}
            self.buckets[client_id] = b

        # Refill based on how much time passed since we last saw this client.
        elapsed = now - b["last"]
        b["tokens"] = min(self.capacity, b["tokens"] + elapsed * self.refill_rate)
        b["last"] = now

        if b["tokens"] >= 1:
            b["tokens"] -= 1
            return True
        return False
