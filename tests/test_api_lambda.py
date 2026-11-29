from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient
from mangum import Mangum

from gateway.api import create_app


def test_api_endpoints_end_to_end(aws_env: dict[str, Any]) -> None:
    app = create_app(
        orchestrator=aws_env["orchestrator"],
        sqs_client=aws_env["sqs"],
        settings=aws_env["settings"],
    )
    client = TestClient(app)

    assert client.get("/health").status_code == 200

    # Sync generate + replay + 409 conflict
    r1 = client.post(
        "/v1/generate",
        headers={"Idempotency-Key": "api-k1"},
        json={"prompt": "Explain DynamoDB conditional writes"},
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["state"] == "SUCCEEDED"
    assert body1["idempotent_replay"] is False

    r2 = client.post(
        "/v1/generate",
        headers={"Idempotency-Key": "api-k1"},
        json={"prompt": "Explain DynamoDB conditional writes"},
    )
    assert r2.status_code == 200
    assert r2.json()["idempotent_replay"] is True
    assert r2.json()["job_id"] == body1["job_id"]

    r_conflict = client.post(
        "/v1/generate",
        headers={"Idempotency-Key": "api-k1"},
        json={"prompt": "Different payload"},
    )
    assert r_conflict.status_code == 409

    # GET job status
    r_get = client.get(f"/v1/jobs/{body1['job_id']}")
    assert r_get.status_code == 200
    assert r_get.json()["state"] == "SUCCEEDED"

    # Unknown outcome + replay returns 202 + reconcile returns 200
    r_unk = client.post(
        "/v1/generate",
        headers={"Idempotency-Key": "api-unk"},
        json={"prompt": "Timeout case", "simulate_fault": "primary:timeout_unknown"},
    )
    assert r_unk.status_code == 200
    unk_id = r_unk.json()["job_id"]
    assert r_unk.json()["billing_safety_hold"] is True

    r_unk_retry = client.post(
        "/v1/generate",
        headers={"Idempotency-Key": "api-unk"},
        json={"prompt": "Timeout case", "simulate_fault": "primary:timeout_unknown"},
    )
    assert r_unk_retry.status_code == 202
    assert r_unk_retry.json()["idempotent_replay"] is True

    r_rec = client.post(
        f"/v1/jobs/{unk_id}/reconcile",
        json={"resolved_state": "RECONCILED_FAILED", "note": "Provider confirmed no charge"},
    )
    assert r_rec.status_code == 200
    assert r_rec.json()["state"] == "RECONCILED_FAILED"

    # Async enqueue to SQS
    r_enq = client.post(
        "/v1/jobs",
        headers={"Idempotency-Key": "api-async-1"},
        json={"prompt": "Background batch task"},
    )
    assert r_enq.status_code == 202
    assert r_enq.json()["queued"] is True

    # Duplicate async enqueue does NOT double-enqueue
    r_enq2 = client.post(
        "/v1/jobs",
        headers={"Idempotency-Key": "api-async-1"},
        json={"prompt": "Background batch task"},
    )
    assert r_enq2.status_code == 202
    assert r_enq2.json()["queued"] is False
    assert r_enq2.json()["idempotent_replay"] is True

    msgs = aws_env["sqs"].receive_message(
        QueueUrl=aws_env["queue_url"], MaxNumberOfMessages=10
    ).get("Messages", [])
    assert len(msgs) == 1

    # Metrics endpoint
    r_met = client.get("/v1/metrics")
    assert r_met.status_code == 200
    assert "stats" in r_met.json()
    assert "circuit_breakers" in r_met.json()


def test_mangum_apigw_v2_event_invocation(aws_env: dict[str, Any]) -> None:
    app = create_app(
        orchestrator=aws_env["orchestrator"],
        sqs_client=aws_env["sqs"],
        settings=aws_env["settings"],
    )
    lambda_handler = Mangum(app, lifespan="off")
    event = {
        "version": "2.0",
        "routeKey": "GET /health",
        "rawPath": "/health",
        "rawQueryString": "",
        "headers": {"host": "example.execute-api.eu-west-1.amazonaws.com"},
        "requestContext": {
            "http": {
                "method": "GET",
                "path": "/health",
                "protocol": "HTTP/1.1",
                "sourceIp": "127.0.0.1",
                "userAgent": "pytest",
            }
        },
        "isBase64Encoded": False,
    }
    resp = lambda_handler(event, {})
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["status"] == "ok"
