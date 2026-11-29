from __future__ import annotations

import json
from typing import Any

import pytest

from gateway.models import GenerateRequest, JobState, ReconcileRequest, StructuredAnswer
from gateway.state_store import InvalidStateTransitionError


def test_happy_path_and_idempotent_replay_zero_extra_billing(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]
    s3 = aws_env["s3"]
    bucket = aws_env["bucket_name"]
    exporter = aws_env["span_exporter"]

    req = GenerateRequest(prompt="Summarize Kubernetes pod eviction")
    res1 = orch.execute("idem-happy-1", req)
    assert res1.state == JobState.SUCCEEDED
    assert res1.provider_used == "primary"
    assert res1.idempotent_replay is False
    assert res1.paid_provider_calls == 1
    assert res1.s3_trace_key is not None
    assert primary.billed_calls == 1
    assert secondary.billed_calls == 0

    # Verify S3 trace archived
    obj = s3.get_object(Bucket=bucket, Key=res1.s3_trace_key)
    trace_doc = json.loads(obj["Body"].read())
    assert trace_doc["state"] == "SUCCEEDED"
    assert trace_doc["provider_used"] == "primary"

    # Verify OpenTelemetry spans emitted
    span_names = {s.name for s in exporter.get_finished_spans()}
    expected_spans = {
        "gateway.execute",
        "idempotency.claim",
        "provider.call",
        "schema.validate",
        "s3.archive",
    }
    assert expected_spans <= span_names

    # Duplicate client retry must replay with ZERO additional provider calls
    res2 = orch.execute("idem-happy-1", req)
    assert res2.idempotent_replay is True
    assert res2.job_id == res1.job_id
    assert res2.result == res1.result
    assert primary.billed_calls == 1
    assert secondary.billed_calls == 0


def test_failover_to_secondary_on_429_and_503(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]

    res1 = orch.execute(
        "idem-429",
        GenerateRequest(prompt="Test rate limit", simulate_fault="primary:rate_limit"),
    )
    assert res1.state == JobState.SUCCEEDED
    assert res1.provider_used == "secondary"
    assert primary.billed_calls == 0
    assert secondary.billed_calls == 1

    res2 = orch.execute(
        "idem-503",
        GenerateRequest(prompt="Test unavailable", simulate_fault="primary:unavailable"),
    )
    assert res2.state == JobState.SUCCEEDED
    assert res2.provider_used == "secondary"
    assert primary.billed_calls == 0
    assert secondary.billed_calls == 2


def test_unknown_outcome_never_double_bills_or_fails_over(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]

    req = GenerateRequest(prompt="Charge sensitive job", simulate_fault="primary:timeout_unknown")
    res1 = orch.execute("idem-unknown-1", req)

    assert res1.state == JobState.UNKNOWN_OUTCOME
    assert res1.billing_safety_hold is True
    assert res1.result is not None
    assert res1.result.deterministic_fallback is True
    assert primary.billed_calls == 1
    assert secondary.billed_calls == 0  # CRITICAL: secondary paid provider NEVER called!

    # Client retries 3 more times with same idempotency key -> ZERO additional paid calls
    for _ in range(3):
        retry_res = orch.execute("idem-unknown-1", req)
        assert retry_res.idempotent_replay is True
        assert retry_res.state == JobState.UNKNOWN_OUTCOME
        assert retry_res.billing_safety_hold is True
    assert primary.billed_calls == 1
    assert secondary.billed_calls == 0


def test_invalid_schema_falls_back_deterministically_without_double_billing(
    aws_env: dict[str, Any],
) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]

    req = GenerateRequest(prompt="Bad JSON test", simulate_fault="primary:invalid_schema")
    res = orch.execute("idem-bad-schema", req)

    assert res.state == JobState.FALLBACK_DETERMINISTIC
    assert res.provider_used == "deterministic_fallback"
    assert res.error_code == "invalid_schema"
    assert res.result is not None
    assert res.result.deterministic_fallback is True
    assert primary.billed_calls == 1
    assert secondary.billed_calls == 0


def test_all_providers_unavailable_uses_deterministic_fallback(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]

    res = orch.execute(
        "idem-all-down",
        GenerateRequest(prompt="Outage test", simulate_fault="all:unavailable"),
    )
    assert res.state == JobState.FALLBACK_DETERMINISTIC
    assert res.provider_used == "deterministic_fallback"
    assert primary.billed_calls == 0
    assert secondary.billed_calls == 0


def test_circuit_breaker_skips_open_primary(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    primary = aws_env["primary"]
    secondary = aws_env["secondary"]

    # 2 failures open the circuit (threshold=2 in fixture)
    orch.execute("cb-1", GenerateRequest(prompt="a", simulate_fault="primary:unavailable"))
    orch.execute("cb-2", GenerateRequest(prompt="b", simulate_fault="primary:unavailable"))
    calls_before = primary.calls

    # 3rd request skips primary immediately without calling it
    res3 = orch.execute("cb-3", GenerateRequest(prompt="c"))
    assert res3.state == JobState.SUCCEEDED
    assert res3.provider_used == "secondary"
    assert primary.calls == calls_before
    assert secondary.billed_calls == 3
    assert orch.stats["circuit_skips"] == 1


def test_reconcile_unknown_outcome_job(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    res = orch.execute(
        "idem-rec-1",
        GenerateRequest(prompt="Reconcile me", simulate_fault="primary:timeout_unknown"),
    )
    assert res.state == JobState.UNKNOWN_OUTCOME

    reconciled = orch.reconcile(
        res.job_id,
        ReconcileRequest(
            resolved_state=JobState.RECONCILED_SUCCEEDED,
            note="Verified provider billing ledger: request succeeded",
            result=StructuredAnswer(summary="Recovered output", confidence=0.95, category="ops"),
        ),
    )
    assert reconciled.state == JobState.RECONCILED_SUCCEEDED
    assert reconciled.reconcile_note == "Verified provider billing ledger: request succeeded"

    # Reconciling again fails because job is no longer UNKNOWN_OUTCOME
    with pytest.raises(InvalidStateTransitionError):
        orch.reconcile(
            res.job_id,
            ReconcileRequest(resolved_state=JobState.RECONCILED_FAILED, note="duplicate"),
        )
