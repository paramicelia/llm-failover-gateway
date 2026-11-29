from __future__ import annotations

import json
import uuid
from typing import Any

import boto3
from fastapi import FastAPI, Header, HTTPException, Response, status
from mangum import Mangum

from gateway.circuit_breaker import CircuitBreakerRegistry
from gateway.config import Settings
from gateway.models import (
    EnqueueResponse,
    GenerateRequest,
    GenerateResponse,
    JobRecord,
    JobState,
    ReconcileRequest,
    compute_payload_hash,
)
from gateway.orchestrator import PaymentSafeOrchestrator
from gateway.providers import DeterministicFallbackProvider, SimulatedProvider
from gateway.s3_archive import S3TraceArchiver
from gateway.state_store import (
    DynamoDBStateStore,
    IdempotencyConflictError,
    InvalidStateTransitionError,
    JobNotFoundError,
)
from gateway.tracing import build_tracer


def create_app(
    orchestrator: PaymentSafeOrchestrator | None = None,
    sqs_client: Any | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    if orchestrator is None:
        ddb = boto3.client("dynamodb", region_name=cfg.aws_region)
        s3 = boto3.client("s3", region_name=cfg.aws_region)
        store = DynamoDBStateStore(ddb, cfg.table_name, cfg.idempotency_ttl_seconds)
        archiver = S3TraceArchiver(s3, cfg.bucket_name) if cfg.bucket_name else None
        tracer, _ = build_tracer(capture_in_memory=False)
        cb = CircuitBreakerRegistry(
            failure_threshold=cfg.cb_failure_threshold,
            recovery_seconds=cfg.cb_recovery_seconds,
        )
        orchestrator = PaymentSafeOrchestrator(
            store=store,
            providers=[SimulatedProvider("primary"), SimulatedProvider("secondary")],
            fallback=DeterministicFallbackProvider(),
            circuit_breaker=cb,
            tracer=tracer,
            archiver=archiver,
        )
    if sqs_client is None and cfg.queue_url:
        sqs_client = boto3.client("sqs", region_name=cfg.aws_region)

    app = FastAPI(title="llm-failover-gateway", version="0.1.0")
    app.state.orchestrator = orchestrator
    app.state.settings = cfg
    app.state.sqs_client = sqs_client

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "llm-failover-gateway", "env": cfg.env}

    @app.post("/v1/generate", response_model=GenerateResponse)
    def generate(
        req: GenerateRequest,
        response: Response,
        idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    ) -> GenerateResponse:
        try:
            res = orchestrator.execute(idempotency_key, req)
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        if res.state in (JobState.IN_FLIGHT, JobState.UNKNOWN_OUTCOME) and res.idempotent_replay:
            response.status_code = status.HTTP_202_ACCEPTED
        return res

    @app.post(
        "/v1/jobs",
        response_model=EnqueueResponse,
        status_code=status.HTTP_202_ACCEPTED,
    )
    def enqueue_job(
        req: GenerateRequest,
        idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    ) -> EnqueueResponse:
        if not cfg.queue_url or sqs_client is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Async SQS queue is not configured",
            )
        payload_hash = compute_payload_hash(req)
        try:
            claimed, record = orchestrator.store.claim_or_get(
                idempotency_key, payload_hash, str(uuid.uuid4())
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

        if claimed:
            body = json.dumps(
                {
                    "idempotency_key": idempotency_key,
                    "job_id": record.job_id,
                    "request": req.model_dump(),
                }
            )
            sqs_client.send_message(QueueUrl=cfg.queue_url, MessageBody=body)
        return EnqueueResponse(
            job_id=record.job_id,
            idempotency_key=idempotency_key,
            state=record.state,
            idempotent_replay=not claimed,
            queued=claimed,
        )

    @app.get("/v1/jobs/{job_id}", response_model=JobRecord)
    def get_job(job_id: str) -> JobRecord:
        record = orchestrator.store.get_by_job_id(job_id)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        return record

    @app.post("/v1/jobs/{job_id}/reconcile", response_model=JobRecord)
    def reconcile_job(job_id: str, req: ReconcileRequest) -> JobRecord:
        try:
            return orchestrator.reconcile(job_id, req)
        except JobNotFoundError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        except (ValueError, InvalidStateTransitionError) as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    @app.get("/v1/metrics")
    def metrics() -> dict[str, Any]:
        return {
            "stats": dict(orchestrator.stats),
            "circuit_breakers": orchestrator.cb.snapshot(),
        }

    return app


app = create_app()
handler = Mangum(app, lifespan="off")
