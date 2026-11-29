from __future__ import annotations

import json
from typing import Any

import boto3

from gateway.circuit_breaker import CircuitBreakerRegistry
from gateway.config import Settings
from gateway.models import GenerateRequest
from gateway.orchestrator import PaymentSafeOrchestrator
from gateway.providers import DeterministicFallbackProvider, SimulatedProvider
from gateway.s3_archive import S3TraceArchiver
from gateway.state_store import DynamoDBStateStore
from gateway.tracing import build_tracer, log_event


def _build_default_orchestrator() -> PaymentSafeOrchestrator:
    cfg = Settings.from_env()
    ddb = boto3.client("dynamodb", region_name=cfg.aws_region)
    s3 = boto3.client("s3", region_name=cfg.aws_region)
    store = DynamoDBStateStore(ddb, cfg.table_name, cfg.idempotency_ttl_seconds)
    archiver = S3TraceArchiver(s3, cfg.bucket_name) if cfg.bucket_name else None
    tracer, _ = build_tracer(capture_in_memory=False)
    cb = CircuitBreakerRegistry(
        failure_threshold=cfg.cb_failure_threshold,
        recovery_seconds=cfg.cb_recovery_seconds,
    )
    return PaymentSafeOrchestrator(
        store=store,
        providers=[SimulatedProvider("primary"), SimulatedProvider("secondary")],
        fallback=DeterministicFallbackProvider(),
        circuit_breaker=cb,
        tracer=tracer,
        archiver=archiver,
    )


def process_sqs_event(
    event: dict[str, Any],
    orchestrator: PaymentSafeOrchestrator,
) -> dict[str, list[dict[str, str]]]:
    """Process an SQS batch with partial-batch failure reporting (DLQ-safe)."""
    failures: list[dict[str, str]] = []
    for record in event.get("Records", []):
        msg_id = record.get("messageId", "unknown")
        try:
            body = json.loads(record["body"])
            idempotency_key = body["idempotency_key"]
            req = GenerateRequest.model_validate(body["request"])
            orchestrator.execute(idempotency_key, req)
        except Exception as exc:
            log_event("sqs_record_failed", message_id=msg_id, error=str(exc))
            failures.append({"itemIdentifier": msg_id})
    return {"batchItemFailures": failures}


def handler(event: dict[str, Any], context: Any = None) -> dict[str, list[dict[str, str]]]:
    orchestrator = _build_default_orchestrator()
    return process_sqs_event(event, orchestrator)
