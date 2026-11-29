from __future__ import annotations

from gateway.circuit_breaker import CircuitBreakerRegistry, CircuitState


def test_circuit_breaker_opens_and_recovers() -> None:
    now = [100.0]
    cb = CircuitBreakerRegistry(
        failure_threshold=2,
        recovery_seconds=15.0,
        clock=lambda: now[0],
    )

    assert cb.allow("primary") is True
    assert cb.state_of("primary") == CircuitState.CLOSED

    cb.record_failure("primary")
    assert cb.state_of("primary") == CircuitState.CLOSED
    cb.record_failure("primary")
    assert cb.state_of("primary") == CircuitState.OPEN
    assert cb.allow("primary") is False

    # Advance past recovery window -> HALF_OPEN allows a single probe
    now[0] += 16.0
    assert cb.state_of("primary") == CircuitState.HALF_OPEN
    assert cb.allow("primary") is True
    assert cb.allow("primary") is False  # second concurrent probe blocked

    # Probe succeeds -> CLOSED
    cb.record_success("primary")
    assert cb.state_of("primary") == CircuitState.CLOSED
    assert cb.allow("primary") is True


def test_circuit_breaker_reopens_on_half_open_failure() -> None:
    now = [10.0]
    cb = CircuitBreakerRegistry(
        failure_threshold=1,
        recovery_seconds=5.0,
        clock=lambda: now[0],
    )
    cb.record_failure("primary")
    assert cb.state_of("primary") == CircuitState.OPEN

    now[0] += 6.0
    assert cb.allow("primary") is True
    cb.record_failure("primary")
    assert cb.state_of("primary") == CircuitState.OPEN
    assert cb.allow("primary") is False
