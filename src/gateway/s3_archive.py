from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any


class S3TraceArchiver:
    """Stores compact JSON execution traces and outcomes in S3."""

    def __init__(self, s3_client: Any, bucket_name: str) -> None:
        self._s3 = s3_client
        self.bucket_name = bucket_name

    def archive(self, job_id: str, payload: dict[str, Any]) -> str:
        date_prefix = datetime.now(UTC).strftime("%Y-%m-%d")
        key = f"traces/{date_prefix}/{job_id}.json"
        body = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
        self._s3.put_object(
            Bucket=self.bucket_name,
            Key=key,
            Body=body,
            ContentType="application/json",
        )
        return key
