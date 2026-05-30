# strategy.py
# The load-balancing decision, isolated behind an interface so it can be swapped later.
from abc import ABC, abstractmethod
from dataclasses import dataclass


class NoHealthyBackendError(Exception):
    """Raised when there are no healthy backends to choose from."""


@dataclass
class Backend:
    host: str
    port: int
    healthy: bool = False     # starts unknown/false until the first health check proves it up
    fails: int = 0            # consecutive health-check failures
    successes: int = 0        # consecutive health-check successes
    in_flight: int = 0        # active requests (unused in v1; needed for LeastConnections in v2)

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"


class LoadBalanceStrategy(ABC):
    """Interface every LB algorithm implements. lb.py depends on THIS, not on a concrete class."""

    @abstractmethod
    def choose_backend(self, healthy_backends: list[Backend]) -> Backend:
        ...


class RoundRobin(LoadBalanceStrategy):
    def __init__(self) -> None:
        self._index = 0

    def choose_backend(self, healthy_backends: list[Backend]) -> Backend:
        if not healthy_backends:
            raise NoHealthyBackendError()
        # Modulo the CURRENT healthy count so the index is always valid even as the set changes.
        backend = healthy_backends[self._index % len(healthy_backends)]
        self._index += 1
        return backend
