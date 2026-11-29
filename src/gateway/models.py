from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class JobState(StrEnum):
    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    SUCCEEDED = "SUCCEEDED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    UNKNOWN_OUTCOME = "UNKNOWN_OUTCOME"
    FALLBACK_DETERMINISTIC = "FALLBACK_DETERMINISTIC"
    RECONCILED_SUCCEEDED = "RECONCILED_SUCCEEDED"
    RECONCILED_FAILED = "RECONCILED_FAILED"


TERMINAL_STATES: frozenset[JobState] = frozenset(
    {
        JobState.SUCCEEDED,
        JobState.FALLBACK_DETERMINISTIC,
        JobState.RECONCILED_SUCCEEDED,
        JobState.RECONCILED_FAILED,
    }
)


class GenerateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=4000)
    model_tier: str = Field(default="standard", pattern="^(standard|fast|premium)$")
    metadata: dict[str, str] = Field(default_factory=dict)
    simulate_fault: str | None = Field(
        default=None,
        description="Optional demo/chaos fault mode for primary or secondary provider.",
    )


class StructuredAnswer(BaseModel):
    summary: str = Field(..., min_length=1, max_length=2000)
    confidence: float = Field(..., ge=0.0, le=1.0)
    category: str = Field(..., min_length=1, max_length=64)
    deterministic_fallback: bool = False


class JobRecord(BaseModel):
    idempotency_key: str
    job_id: str
    payload_hash: str
    state: JobState
    attempts: int = 0
    paid_provider_calls: int = 0
    provider_used: str | None = None
    result: StructuredAnswer | None = None
    s3_trace_key: str | None = None
    error_code: str | None = None
    reconcile_note: str | None = None
    created_at: str
    updated_at: str
    ttl: int


class GenerateResponse(BaseModel):
    job_id: str
    idempotency_key: str
    state: JobState
    provider_used: str | None = None
    idempotent_replay: bool = False
    billing_safety_hold: bool = False
    paid_provider_calls: int = 0
    s3_trace_key: str | None = None
    result: StructuredAnswer | None = None
    error_code: str | None = None


class EnqueueResponse(BaseModel):
    job_id: str
    idempotency_key: str
    state: JobState
    idempotent_replay: bool = False
    queued: bool = True


class ReconcileRequest(BaseModel):
    resolved_state: JobState = Field(
        ...,
        description="Must be RECONCILED_SUCCEEDED or RECONCILED_FAILED.",
    )
    note: str = Field(..., min_length=1, max_length=500)
    result: StructuredAnswer | None = None


def compute_payload_hash(req: GenerateRequest) -> str:
    canonical: dict[str, Any] = {
        "prompt": req.prompt,
        "model_tier": req.model_tier,
        "metadata": req.metadata,
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()
