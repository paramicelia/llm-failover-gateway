from __future__ import annotations

import time
import uuid
from typing import Any

from opentelemetry import trace
from pydantic import ValidationError

from gateway.circuit_breaker import CircuitBreakerRegistry
from gateway.models import (
    TERMINAL_STATES,
    GenerateRequest,
    GenerateResponse,
    JobRecord,
    JobState,
    ReconcileRequest,
    StructuredAnswer,
    compute_payload_hash,
)
from gateway.providers import (
    DeterministicFallbackProvider,
    ProviderOutcomeUnknownError,
    ProviderRateLimitError,
    ProviderSchemaError,
    ProviderUnavailableError,
)
from gateway.s3_archive import S3TraceArchiver
from gateway.state_store import DynamoDBStateStore, JobNotFoundError
from gateway.tracing import log_event


class PaymentSafeOrchestrator:
    """Executes LLM requests with atomic idempotency, failover, and zero double-billing."""

    def __init__(
        self,
        store: DynamoDBStateStore,
        providers: list[Any],
        fallback: DeterministicFallbackProvider,
        circuit_breaker: CircuitBreakerRegistry,
        tracer: trace.Tracer,
        archiver: S3TraceArchiver | None = None,
    ) -> None:
        self.store = store
        self.providers = providers
        self.fallback = fallback
        self.cb = circuit_breaker
        self.tracer = tracer
        self.archiver = archiver
        self.stats: dict[str, int] = {
            "requests": 0,
            "idempotent_replays": 0,
            "primary_success": 0,
            "secondary_failover_success": 0,
            "deterministic_fallbacks": 0,
            "unknown_outcome_holds": 0,
            "circuit_skips": 0,
        }

    def execute(self, idempotency_key: str, req: GenerateRequest) -> GenerateResponse:
        self.stats["requests"] += 1
        t0 = time.perf_counter()
        payload_hash = compute_payload_hash(req)
        new_job_id = str(uuid.uuid4())

        with self.tracer.start_as_current_span("gateway.execute") as root_span:
            root_span.set_attribute("idempotency_key", idempotency_key)
            with self.tracer.start_as_current_span("idempotency.claim"):
                claimed, record = self.store.claim_or_get(idempotency_key, payload_hash, new_job_id)

            root_span.set_attribute("job_id", record.job_id)
            root_span.set_attribute("idempotent_replay", not claimed)

            if not claimed:
                # If already terminal, IN_FLIGHT, or UNKNOWN_OUTCOME -> NEVER call paid provider!
                if record.state != JobState.PENDING:
                    self.stats["idempotent_replays"] += 1
                    log_event(
                        "idempotent_replay",
                        job_id=record.job_id,
                        idempotency_key=idempotency_key,
                        state=record.state.value,
                    )
                    return self._response_from_record(record, idempotent_replay=True)

            # Atomically move PENDING -> IN_FLIGHT before touching any paid provider
            record = self.store.transition(
                idempotency_key,
                expected_states=(JobState.PENDING,),
                new_state=JobState.IN_FLIGHT,
                increment_attempts=1,
            )

            return self._run_provider_chain(record, req, t0)

    def _run_provider_chain(
        self,
        record: JobRecord,
        req: GenerateRequest,
        t0: float,
    ) -> GenerateResponse:
        trace_events: list[dict[str, Any]] = []
        last_error_code = "all_providers_skipped"

        for idx, provider in enumerate(self.providers):
            pname = provider.name
            with self.tracer.start_as_current_span("circuit_breaker.check") as cb_span:
                cb_span.set_attribute("provider", pname)
                allowed = self.cb.allow(pname)
                cb_span.set_attribute("allowed", allowed)
            if not allowed:
                self.stats["circuit_skips"] += 1
                trace_events.append({"provider": pname, "outcome": "circuit_open_skipped"})
                last_error_code = "circuit_open"
                continue

            with self.tracer.start_as_current_span("provider.call") as call_span:
                call_span.set_attribute("provider", pname)
                try:
                    raw = provider.invoke(req, idempotency_key=record.idempotency_key)
                except ProviderOutcomeUnknownError as exc:
                    self.cb.record_failure(pname)
                    self.stats["unknown_outcome_holds"] += 1
                    call_span.set_attribute("outcome", "unknown_outcome")
                    trace_events.append({"provider": pname, "outcome": "unknown_outcome"})

                    fb_answer = self.fallback.generate(req, reason="billing_safety_hold")
                    s3_key = self._archive(
                        record.job_id,
                        {
                            "job_id": record.job_id,
                            "idempotency_key": record.idempotency_key,
                            "state": JobState.UNKNOWN_OUTCOME.value,
                            "provider_attempted": pname,
                            "error": str(exc),
                            "events": trace_events,
                            "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                        },
                    )
                    updated = self.store.transition(
                        record.idempotency_key,
                        expected_states=(JobState.IN_FLIGHT,),
                        new_state=JobState.UNKNOWN_OUTCOME,
                        increment_paid_calls=1,
                        provider_used=pname,
                        result=fb_answer,
                        s3_trace_key=s3_key,
                        error_code=exc.code,
                    )
                    log_event(
                        "billing_safety_hold",
                        job_id=updated.job_id,
                        provider=pname,
                        error_code=exc.code,
                    )
                    return self._response_from_record(updated, idempotent_replay=False)

                except (ProviderRateLimitError, ProviderUnavailableError) as exc:
                    self.cb.record_failure(pname)
                    call_span.set_attribute("outcome", exc.code)
                    trace_events.append({"provider": pname, "outcome": exc.code})
                    last_error_code = exc.code
                    log_event(
                        "provider_failover",
                        job_id=record.job_id,
                        provider=pname,
                        error_code=exc.code,
                    )
                    continue

                except ProviderSchemaError as exc:
                    # Provider responded (potentially billed) with malformed output:
                    # fall back deterministically ($0) rather than billing a second paid provider.
                    self.cb.record_failure(pname)
                    call_span.set_attribute("outcome", exc.code)
                    trace_events.append({"provider": pname, "outcome": exc.code})
                    return self._complete_deterministic_fallback(
                        record,
                        req,
                        reason=exc.code,
                        trace_events=trace_events,
                        t0=t0,
                        paid_calls=1,
                    )

            with self.tracer.start_as_current_span("schema.validate") as val_span:
                try:
                    answer = StructuredAnswer.model_validate(raw)
                    val_span.set_attribute("valid", True)
                except ValidationError:
                    val_span.set_attribute("valid", False)
                    self.cb.record_failure(pname)
                    trace_events.append({"provider": pname, "outcome": "invalid_schema"})
                    return self._complete_deterministic_fallback(
                        record,
                        req,
                        reason="invalid_schema",
                        trace_events=trace_events,
                        t0=t0,
                        paid_calls=1,
                    )

            self.cb.record_success(pname)
            if idx == 0:
                self.stats["primary_success"] += 1
            else:
                self.stats["secondary_failover_success"] += 1
            trace_events.append({"provider": pname, "outcome": "succeeded"})

            s3_key = self._archive(
                record.job_id,
                {
                    "job_id": record.job_id,
                    "idempotency_key": record.idempotency_key,
                    "state": JobState.SUCCEEDED.value,
                    "provider_used": pname,
                    "events": trace_events,
                    "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
                },
            )
            updated = self.store.transition(
                record.idempotency_key,
                expected_states=(JobState.IN_FLIGHT,),
                new_state=JobState.SUCCEEDED,
                increment_paid_calls=1,
                provider_used=pname,
                result=answer,
                s3_trace_key=s3_key,
            )
            log_event(
                "generation_succeeded",
                job_id=updated.job_id,
                provider=pname,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            )
            return self._response_from_record(updated, idempotent_replay=False)

        return self._complete_deterministic_fallback(
            record,
            req,
            reason=last_error_code,
            trace_events=trace_events,
            t0=t0,
            paid_calls=0,
        )

    def _complete_deterministic_fallback(
        self,
        record: JobRecord,
        req: GenerateRequest,
        *,
        reason: str,
        trace_events: list[dict[str, Any]],
        t0: float,
        paid_calls: int,
    ) -> GenerateResponse:
        self.stats["deterministic_fallbacks"] += 1
        answer = self.fallback.generate(req, reason=reason)
        trace_events.append({"provider": self.fallback.name, "outcome": reason})
        s3_key = self._archive(
            record.job_id,
            {
                "job_id": record.job_id,
                "idempotency_key": record.idempotency_key,
                "state": JobState.FALLBACK_DETERMINISTIC.value,
                "provider_used": self.fallback.name,
                "reason": reason,
                "events": trace_events,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
            },
        )
        updated = self.store.transition(
            record.idempotency_key,
            expected_states=(JobState.IN_FLIGHT,),
            new_state=JobState.FALLBACK_DETERMINISTIC,
            increment_paid_calls=paid_calls,
            provider_used=self.fallback.name,
            result=answer,
            s3_trace_key=s3_key,
            error_code=reason,
        )
        log_event(
            "deterministic_fallback",
            job_id=updated.job_id,
            reason=reason,
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
        )
        return self._response_from_record(updated, idempotent_replay=False)

    def reconcile(self, job_id: str, req: ReconcileRequest) -> JobRecord:
        if req.resolved_state not in (JobState.RECONCILED_SUCCEEDED, JobState.RECONCILED_FAILED):
            raise ValueError("resolved_state must be RECONCILED_SUCCEEDED or RECONCILED_FAILED")
        record = self.store.get_by_job_id(job_id)
        if record is None:
            raise JobNotFoundError(f"Job '{job_id}' not found")
        updated = self.store.transition(
            record.idempotency_key,
            expected_states=(JobState.UNKNOWN_OUTCOME,),
            new_state=req.resolved_state,
            result=req.result,
            reconcile_note=req.note,
        )
        log_event(
            "job_reconciled",
            job_id=job_id,
            resolved_state=req.resolved_state.value,
            note=req.note,
        )
        return updated

    def _archive(self, job_id: str, payload: dict[str, Any]) -> str | None:
        if self.archiver is None:
            return None
        with self.tracer.start_as_current_span("s3.archive"):
            return self.archiver.archive(job_id, payload)

    @staticmethod
    def _response_from_record(record: JobRecord, *, idempotent_replay: bool) -> GenerateResponse:
        return GenerateResponse(
            job_id=record.job_id,
            idempotency_key=record.idempotency_key,
            state=record.state,
            provider_used=record.provider_used,
            idempotent_replay=idempotent_replay,
            billing_safety_hold=(record.state == JobState.UNKNOWN_OUTCOME),
            paid_provider_calls=record.paid_provider_calls,
            s3_trace_key=record.s3_trace_key,
            result=record.result if record.state in TERMINAL_STATES or record.result else None,
            error_code=record.error_code,
        )
