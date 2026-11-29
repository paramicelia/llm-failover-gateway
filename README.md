# llm-failover-gateway

[![CI](https://github.com/paramicelia/llm-failover-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/paramicelia/llm-failover-gateway/actions/workflows/ci.yml)

Payment-safe serverless LLM gateway on **AWS** (`FastAPI` + `Mangum` Lambda, `API Gateway HTTP API v2`, `DynamoDB`, `SQS + DLQ`, `S3`, `CloudWatch`, `OpenTelemetry`, `Terraform`).

Built to demonstrate production reliability patterns for paid LLM APIs: **atomic idempotency**, **zero double-billing on ambiguous timeouts**, **circuit-broken multi-provider failover**, **strict Pydantic schema validation**, and **least-privilege Terraform IaC**.

---

## Architecture

```mermaid
flowchart LR
    Client["Client (Idempotency-Key)"] --> APIGW["API Gateway HTTP API v2"]
    APIGW --> ApiLambda["API Lambda (FastAPI + Mangum, arm64)"]
    ApiLambda -->|atomic conditional Put/Update| DDB["DynamoDB (PAY_PER_REQUEST + TTL + GSI)"]
    ApiLambda -->|async /v1/jobs| SQS["SQS Queue"]
    SQS -->|batch + ReportBatchItemFailures| WorkerLambda["Worker Lambda (arm64)"]
    SQS -.->|maxReceiveCount=3| DLQ["SQS Dead-Letter Queue"]
    WorkerLambda --> DDB
    ApiLambda -->|circuit breaker + failover| Providers["Primary -> Secondary -> Deterministic ($0)"]
    WorkerLambda --> Providers
    ApiLambda -->|JSON trace| S3["S3 Traces Bucket (AES256, 30d TTL)"]
    WorkerLambda --> S3
    ApiLambda --> CW["CloudWatch Logs, Dashboard & Alarms + OTel"]
    WorkerLambda --> CW
```

## Core Safety Invariants

1. **Intent-before-call (`DynamoDB` conditional writes):** Every request writes `state = PENDING` with `attribute_not_exists(pk)` before calling any paid provider. Reusing an `Idempotency-Key` with a different request body returns `409 Conflict`; replaying with the same payload returns the stored result with `0` extra provider calls.
2. **Zero double-billing on `UNKNOWN_OUTCOME`:** Failures are strictly separated into:
   - **Pre-billing failures** (`429 Rate Limit`, `503 Unavailable`, `ConnectTimeout`) -> safe to fail over to the secondary paid provider.
   - **Post-send ambiguous failures** (`ReadTimeout` / dropped connection after dispatch) -> job transitions atomically `IN_FLIGHT -> UNKNOWN_OUTCOME`, **stops the paid provider chain immediately**, serves a `$0` deterministic fallback with `billing_safety_hold: true`, and requires explicit reconciliation (`POST /v1/jobs/{job_id}/reconcile`).
   - **Malformed provider output (`invalid_schema`)** -> provider already responded/billed, so the gateway falls back deterministically (`$0`) instead of billing a second paid provider.
3. **Circuit breaker (`CLOSED -> OPEN -> HALF_OPEN`):** Per-provider sliding failure threshold skips degraded providers to protect tail latency, then probes recovery after the cooldown window.
4. **Partial-batch SQS worker (`ReportBatchItemFailures`):** Valid messages in a batch commit cleanly while poison messages retry and land in the DLQ, triggering a CloudWatch alarm.

## Chaos Simulation Results

Reproducible run (`python scripts/chaos_sim.py`, `seed=42`, `moto` DynamoDB + S3 — full output in [`CHAOS_REPORT.md`](CHAOS_REPORT.md)):

| Metric | Measured Result |
|---|---|
| Total fault-injected requests | 200 (138 unique keys, 62 replays) |
| Primary / Secondary paid calls | 87 / 26 |
| **Double-billed idempotency keys** | **0** |
| Circuit-breaker fast-skips | 10 |
| OpenTelemetry spans captured | 1,004 |
| Outcome breakdown | `128` `SUCCEEDED`, `49` `FALLBACK_DETERMINISTIC`, `23` `UNKNOWN_OUTCOME` |

GitHub Actions CI fails the build if `double_bills > 0`.

## API Endpoints

- `GET /health` - service liveness check
- `POST /v1/generate` (header `Idempotency-Key`) - synchronous payment-safe generation
- `POST /v1/jobs` (header `Idempotency-Key`) - atomic claim + async SQS enqueue (`202 Accepted`)
- `GET /v1/jobs/{job_id}` - DynamoDB GSI status lookup
- `POST /v1/jobs/{job_id}/reconcile` - resolve `UNKNOWN_OUTCOME` jobs to `RECONCILED_SUCCEEDED` or `RECONCILED_FAILED`
- `GET /v1/metrics` - in-process counters and per-provider circuit breaker states

## AWS Infrastructure (Terraform)

All resources live in [`infra/terraform/`](infra/terraform/):
- **Compute:** 2 Python 3.12 `arm64` (Graviton2) Lambda functions + API Gateway HTTP API v2 (with throttling limits).
- **State & Messaging:** DynamoDB (`PAY_PER_REQUEST`, PITR, TTL, `job_id-index` GSI), SQS queue + DLQ (`maxReceiveCount = 3`), S3 traces bucket (AES256, public access blocked, 30-day lifecycle expiry).
- **Security:** Separate least-privilege IAM roles for API Lambda and Worker Lambda (scoped ARNs, no `*` resource wildcards).
- **Observability & Cost Guard:** CloudWatch Log Groups (14-day retention), Operations Dashboard, 4 Metric Alarms (API/Worker Lambda errors, API 5xx, SQS DLQ > 0), and a `$5/month` AWS Budget cap.
- **Estimated idle cost on AWS Free Tier:** `~$0/month` (all serverless / pay-per-request).

## Local Development & Verification

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt
make lint
make test
make chaos
```

## Deploy to AWS Free Tier

Prerequisites: AWS CLI configured (`aws configure`) and Terraform `>= 1.6`.

```bash
./scripts/deploy.sh
# Smoke-test the live API Gateway URL printed by Terraform:
python3 scripts/smoke_live.py https://<api-id>.execute-api.eu-west-1.amazonaws.com
```

## Live AWS Deployment (`eu-north-1`)

Deployed via Terraform (27 AWS resources) and verified end-to-end with `scripts/smoke_live.py`:
- **Live health endpoint:** `https://jamoso0r8h.execute-api.eu-north-1.amazonaws.com/health`
- **Verified live checks:** `GET /health`, `POST /v1/generate`, idempotent replay (`0` extra provider calls), `409 Conflict` on mismatched payload, `UNKNOWN_OUTCOME` billing-safety hold, live S3 trace archival (`traces/...json`), DynamoDB state records, and 4 CloudWatch Metric Alarms + `$5/month` AWS Budget cap.

## Honest Scope & Limitations

- The live AWS endpoint runs in simulated provider mode by default (deterministic fault injection via `simulate_fault`) with API Gateway throttling (`20 req/s`, burst `50`) so anyone can test idempotency and failover safely at `$0` LLM API cost.
- Automated tests (`pytest`) and the 200-request chaos simulation run against `moto` AWS service emulation (`boto3` -> mocked DynamoDB, SQS, S3), and Terraform configs are validated via `terraform fmt -check` + `terraform validate` in GitHub Actions CI.
- The in-process circuit breaker is per-Lambda execution environment; for high-RPS multi-instance deployments, circuit state should be shared in Redis/DynamoDB.
