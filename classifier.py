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
    def __init__(self, limiter: RateLimiter) -> None:
        self.limiter = limiter

    def classify(self, client_id: str, request) -> Verdict:
        if self.limiter.allow(client_id):
            return Verdict.NORMAL
        return Verdict.SUSPICIOUS
