from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitOpenError(RuntimeError):
    """Raised when a provider circuit breaker is open."""


@dataclass
class _ProviderCircuit:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    half_open_probe_in_flight: bool = False


class CircuitBreakerRegistry:
    """Per-provider circuit breaker with CLOSED -> OPEN -> HALF_OPEN state machine."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_seconds: float = 30.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_seconds = max(0.0, recovery_seconds)
        self._clock = clock or time.monotonic
        self._circuits: dict[str, _ProviderCircuit] = {}

    def _get(self, provider: str) -> _ProviderCircuit:
        if provider not in self._circuits:
            self._circuits[provider] = _ProviderCircuit()
        return self._circuits[provider]

    def allow(self, provider: str) -> bool:
        c = self._get(provider)
        if c.state == CircuitState.CLOSED:
            return True
        if c.state == CircuitState.OPEN:
            elapsed = self._clock() - c.opened_at
            if elapsed >= self.recovery_seconds:
                c.state = CircuitState.HALF_OPEN
                c.half_open_probe_in_flight = True
                return True
            return False
        if c.state == CircuitState.HALF_OPEN:
            if not c.half_open_probe_in_flight:
                c.half_open_probe_in_flight = True
                return True
            return False
        return False

    def record_success(self, provider: str) -> None:
        c = self._get(provider)
        c.state = CircuitState.CLOSED
        c.consecutive_failures = 0
        c.opened_at = 0.0
        c.half_open_probe_in_flight = False

    def record_failure(self, provider: str) -> None:
        c = self._get(provider)
        if c.state == CircuitState.HALF_OPEN:
            c.state = CircuitState.OPEN
            c.opened_at = self._clock()
            c.half_open_probe_in_flight = False
            c.consecutive_failures = self.failure_threshold
            return
        c.consecutive_failures += 1
        if c.consecutive_failures >= self.failure_threshold:
            c.state = CircuitState.OPEN
            c.opened_at = self._clock()

    def state_of(self, provider: str) -> CircuitState:
        c = self._get(provider)
        if c.state == CircuitState.OPEN and (self._clock() - c.opened_at) >= self.recovery_seconds:
            return CircuitState.HALF_OPEN
        return c.state

    def snapshot(self) -> dict[str, dict[str, object]]:
        return {
            name: {
                "state": self.state_of(name).value,
                "consecutive_failures": c.consecutive_failures,
            }
            for name, c in self._circuits.items()
        }
