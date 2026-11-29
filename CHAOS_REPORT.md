# Chaos Simulation Report

Reproducible fault-injection run (`seed=42`, `moto` DynamoDB + S3).

## Headline Safety & Reliability

| Metric | Value |
|---|---|
| Total requests dispatched | 200 |
| Unique idempotency keys | 138 |
| Idempotent replays served (0 extra provider calls) | 62 |
| Primary paid provider calls | 87 |
| Secondary paid provider calls | 26 |
| **Double-billed idempotency keys** | **0** |
| Circuit-breaker fast-skips | 10 |
| OpenTelemetry spans captured | 1004 |
| Local end-to-end latency (p50 / p95) | 13.73 ms / 83.6 ms |

## Final State Breakdown

| State | Count |
|---|---|
| `FALLBACK_DETERMINISTIC` | 49 |
| `SUCCEEDED` | 128 |
| `UNKNOWN_OUTCOME` | 23 |
