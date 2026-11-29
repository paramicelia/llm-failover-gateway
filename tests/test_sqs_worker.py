from __future__ import annotations

import json
from typing import Any

from gateway.models import JobState
from gateway.worker import process_sqs_event


def test_sqs_worker_processes_valid_and_reports_partial_failures(aws_env: dict[str, Any]) -> None:
    orch = aws_env["orchestrator"]
    store = aws_env["store"]

    event = {
        "Records": [
            {
                "messageId": "msg-ok-1",
                "body": json.dumps(
                    {
                        "idempotency_key": "sqs-k1",
                        "request": {"prompt": "Async job 1"},
                    }
                ),
            },
            {
                "messageId": "msg-bad-json",
                "body": "not-valid-json{{{",
            },
            {
                "messageId": "msg-ok-2",
                "body": json.dumps(
                    {
                        "idempotency_key": "sqs-k2",
                        "request": {
                            "prompt": "Async job 2 failover",
                            "simulate_fault": "primary:rate_limit",
                        },
                    }
                ),
            },
        ]
    }

    result = process_sqs_event(event, orch)
    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad-json"}]}

    rec1 = store.get_by_idempotency_key("sqs-k1")
    rec2 = store.get_by_idempotency_key("sqs-k2")
    assert rec1 is not None and rec1.state == JobState.SUCCEEDED
    assert rec2 is not None and rec2.state == JobState.SUCCEEDED
    assert rec2.provider_used == "secondary"
    assert rec1.s3_trace_key is not None
