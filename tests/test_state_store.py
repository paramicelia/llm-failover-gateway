from __future__ import annotations

from typing import Any

import pytest

from gateway.models import GenerateRequest, JobState, StructuredAnswer, compute_payload_hash
from gateway.state_store import IdempotencyConflictError, InvalidStateTransitionError


def test_atomic_claim_and_duplicate_replay(aws_env: dict[str, Any]) -> None:
    store = aws_env["store"]
    h = compute_payload_hash(GenerateRequest(prompt="hello"))

    claimed1, rec1 = store.claim_or_get("key-1", h, "job-1")
    assert claimed1 is True
    assert rec1.state == JobState.PENDING
    assert rec1.job_id == "job-1"

    claimed2, rec2 = store.claim_or_get("key-1", h, "job-2")
    assert claimed2 is False
    assert rec2.job_id == "job-1"


def test_claim_conflict_on_different_payload(aws_env: dict[str, Any]) -> None:
    store = aws_env["store"]
    h1 = compute_payload_hash(GenerateRequest(prompt="prompt A"))
    h2 = compute_payload_hash(GenerateRequest(prompt="prompt B"))

    store.claim_or_get("key-conflict", h1, "job-a")
    with pytest.raises(IdempotencyConflictError):
        store.claim_or_get("key-conflict", h2, "job-b")


def test_valid_and_invalid_state_transitions(aws_env: dict[str, Any]) -> None:
    store = aws_env["store"]
    h = compute_payload_hash(GenerateRequest(prompt="transition test"))
    store.claim_or_get("key-tr", h, "job-tr")

    # Cannot jump directly from PENDING -> SUCCEEDED
    with pytest.raises(InvalidStateTransitionError):
        store.transition("key-tr", (JobState.IN_FLIGHT,), JobState.SUCCEEDED)

    in_flight = store.transition(
        "key-tr",
        (JobState.PENDING,),
        JobState.IN_FLIGHT,
        increment_attempts=1,
    )
    assert in_flight.state == JobState.IN_FLIGHT
    assert in_flight.attempts == 1

    ans = StructuredAnswer(summary="ok", confidence=0.9, category="general")
    done = store.transition(
        "key-tr",
        (JobState.IN_FLIGHT,),
        JobState.SUCCEEDED,
        increment_paid_calls=1,
        provider_used="primary",
        result=ans,
    )
    assert done.state == JobState.SUCCEEDED
    assert done.paid_provider_calls == 1

    # Cannot transition out of terminal SUCCEEDED
    with pytest.raises(InvalidStateTransitionError):
        store.transition("key-tr", (JobState.IN_FLIGHT,), JobState.UNKNOWN_OUTCOME)


def test_get_by_job_id_uses_gsi(aws_env: dict[str, Any]) -> None:
    store = aws_env["store"]
    h = compute_payload_hash(GenerateRequest(prompt="gsi lookup"))
    store.claim_or_get("key-gsi", h, "job-gsi-123")

    found = store.get_by_job_id("job-gsi-123")
    assert found is not None
    assert found.idempotency_key == "key-gsi"
    assert store.get_by_job_id("nonexistent-id") is None
