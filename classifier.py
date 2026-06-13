# classifier.py
# Turns signals into a verdict: NORMAL vs SUSPICIOUS.
# In v2 the only signal is the rate limiter. In v4 this gets behavioral/JA3 logic --
# same interface, so lb.py never changes.
from abc import ABC, abstractmethod
from enum import Enum

from ratelimiter import RateLimiter


class Verdict(Enum):
    NORMAL = "normal"
    SUSPICIOUS = "suspicious"


class ClientClassifier(ABC):
    @abstractmethod
    def classify(self, client_id: str, request) -> Verdict:
        ...


class RateBasedClassifier(ClientClassifier):
    def __init__(self, limiter: RateLimiter, sticky: bool = True) -> None:
        self.limiter = limiter
        self.sticky = sticky
        self.flagged = set()                 # client_ids permanently trapped (until reset)

    def classify(self, client_id: str, request) -> Verdict:
        if self.sticky and client_id in self.flagged:
            return Verdict.SUSPICIOUS         # already caught -> stays in the dead end
        if self.limiter.allow(client_id):
            return Verdict.NORMAL
        if self.sticky:
            self.flagged.add(client_id)       # first breach -> trap permanently
        return Verdict.SUSPICIOUS


# --- Stage 4 additions ---
import time
from collections import defaultdict, deque

import config


# --- per-request signal functions: each returns a weight contribution (0.0 if not tripped) ---

def signal_user_agent(request) -> float:
    ua = (request.headers.get("User-Agent") or "").strip().lower()
    if not ua:
        return config.W_EMPTY_USER_AGENT
    if any(tool in ua for tool in config.SCANNER_UAS):
        return config.W_BAD_USER_AGENT
    return 0.0


def signal_path_scanning(request) -> float:
    path = request.path
    if any(path.startswith(p) for p in config.SUSPICIOUS_PATHS):
        return config.W_PATH_SCANNING
    return 0.0


def signal_bad_ja3(request) -> float:
    # SIMULATED JA3: the client supplies the hash via header (dev affordance, like X-Client-Id).
    # Real JA3 is computed from the TLS ClientHello and needs TLS termination — see §7.
    ja3 = request.headers.get("X-JA3")
    if ja3 and ja3 in config.BAD_JA3_HASHES:
        return config.W_BAD_JA3
    return 0.0


class BehavioralClassifier(ClientClassifier):
    """
    Weighted multi-signal classifier behind the SAME ClientClassifier interface.
    Combines: rate breach + User-Agent + path scanning + request cadence + (simulated) JA3.
    score >= SUSPICION_THRESHOLD  ->  SUSPICIOUS. Sticky: once flagged, stays flagged.
    """
    def __init__(self, limiter, sticky: bool = True):
        self.limiter = limiter
        self.sticky = sticky
        self.flagged = set()                                   # same attr admin reset clears
        self._recent = defaultdict(lambda: deque(maxlen=config.CADENCE_WINDOW))

    # --- stateful signals (need per-client history) ---

    def _signal_rate_breach(self, client_id: str) -> float:
        # limiter.allow() records this request; over-limit => breach.
        return 0.0 if self.limiter.allow(client_id) else config.W_RATE_BREACH

    def _signal_fast_cadence(self, client_id: str) -> float:
        now = time.monotonic()
        dq = self._recent[client_id]
        dq.append(now)
        if len(dq) < 2:
            return 0.0
        stamps = list(dq)
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        mean_gap = sum(gaps) / len(gaps)
        return config.W_FAST_CADENCE if mean_gap < config.CADENCE_MIN_GAP else 0.0

    # --- combine everything ---

    def score(self, client_id: str, request) -> float:
        return (
            self._signal_rate_breach(client_id)
            + self._signal_fast_cadence(client_id)
            + signal_user_agent(request)
            + signal_path_scanning(request)
            + signal_bad_ja3(request)
        )

    def classify(self, client_id: str, request) -> Verdict:
        if self.sticky and client_id in self.flagged:
            return Verdict.SUSPICIOUS                          # already caught -> stays trapped
        total = self.score(client_id, request)
        if total >= config.SUSPICION_THRESHOLD:
            if self.sticky:
                self.flagged.add(client_id)
            return Verdict.SUSPICIOUS
        return Verdict.NORMAL
