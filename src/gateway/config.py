from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    table_name: str = "llm-failover-gateway-jobs"
    queue_url: str = ""
    bucket_name: str = "llm-failover-gateway-traces"
    aws_region: str = "eu-west-1"
    provider_timeout_ms: int = 3000
    cb_failure_threshold: int = 3
    cb_recovery_seconds: float = 30.0
    idempotency_ttl_seconds: int = 7 * 24 * 3600
    otel_endpoint: str = ""
    env: str = "dev"

    @classmethod
    def from_env(cls) -> Settings:
        return cls(
            table_name=os.getenv("TABLE_NAME", cls.table_name),
            queue_url=os.getenv("QUEUE_URL", cls.queue_url),
            bucket_name=os.getenv("BUCKET_NAME", cls.bucket_name),
            aws_region=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", cls.aws_region)),
            provider_timeout_ms=int(
                os.getenv("PROVIDER_TIMEOUT_MS", str(cls.provider_timeout_ms))
            ),
            cb_failure_threshold=int(
                os.getenv("CB_FAILURE_THRESHOLD", str(cls.cb_failure_threshold))
            ),
            cb_recovery_seconds=float(
                os.getenv("CB_RECOVERY_SECONDS", str(cls.cb_recovery_seconds))
            ),
            idempotency_ttl_seconds=int(
                os.getenv("IDEMPOTENCY_TTL_SECONDS", str(cls.idempotency_ttl_seconds))
            ),
            otel_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", ""),
            env=os.getenv("ENV", cls.env),
        )
