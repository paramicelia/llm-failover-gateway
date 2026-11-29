#!/usr/bin/env python3
"""Reproducible 200-request fault-injection chaos simulation against moto DynamoDB + S3.

Verifies the core billing-safety invariant:
  ZERO double-billed idempotency keys under mixed retries, 429s, 503s,
  invalid schemas, and post-send read timeouts (UNKNOWN_OUTCOME).
"""

from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-west-1")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from gateway.circuit_breaker import CircuitBreakerRegistry  # noqa: E402
from gateway.models import GenerateRequest  # noqa: E402
from gateway.orchestrator import PaymentSafeOrchestrator  # noqa: E402
from gateway.providers import DeterministicFallbackProvider, SimulatedProvider  # noqa: E402
from gateway.s3_archive import S3TraceArchiver  # noqa: E402
from gateway.state_store import DynamoDBStateStore  # noqa: E402
from gateway.tracing import build_tracer  # noqa: E402


def run_simulation(total_requests: int = 200, seed: int = 42) -> dict[str, object]:
    rng = random.Random(seed)

    with mock_aws():
        region = "eu-west-1"
        ddb = boto3.client("dynamodb", region_name=region)
        s3 = boto3.client("s3", region_name=region)

        table_name = "chaos-jobs"
        ddb.create_table(
            TableName=table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "job_id", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "job_id-index",
                    "KeySchema": [{"AttributeName": "job_id", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        bucket = "chaos-traces"
        s3.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": region},
        )

        primary = SimulatedProvider("primary")
        secondary = SimulatedProvider("secondary")
        cb = CircuitBreakerRegistry(failure_threshold=4, recovery_seconds=0.05)
        tracer, exporter = build_tracer(capture_in_memory=True)
        orch = PaymentSafeOrchestrator(
            store=DynamoDBStateStore(ddb, table_name),
            providers=[primary, secondary],
            fallback=DeterministicFallbackProvider(),
            circuit_breaker=cb,
            tracer=tracer,
            archiver=S3TraceArchiver(s3, bucket),
        )

        fault_pool = [
            None,
            None,
            None,
            None,
            "primary:rate_limit",
            "primary:unavailable",
            "primary:timeout_unknown",
            "primary:invalid_schema",
            "all:unavailable",
        ]

        seen_keys: list[tuple[str, GenerateRequest]] = []
        state_counts: Counter[str] = Counter()
        latencies_ms: list[float] = []
        replays = 0

        for i in range(total_requests):
            if seen_keys and rng.random() < 0.25:
                key, req = rng.choice(seen_keys)
            else:
                key = f"chaos-key-{i}"
                fault = rng.choice(fault_pool)
                req = GenerateRequest(prompt=f"Chaos request #{i}", simulate_fault=fault)
                seen_keys.append((key, req))

            t0 = time.perf_counter()
            res = orch.execute(key, req)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            state_counts[res.state.value] += 1
            if res.idempotent_replay:
                replays += 1

        all_billed = primary.billed_keys + secondary.billed_keys
        billed_per_key = Counter(all_billed)
        double_billed_keys = [k for k, count in billed_per_key.items() if count > 1]
        spans_count = len(exporter.get_finished_spans()) if exporter else 0

        sorted_lat = sorted(latencies_ms)
        p50 = statistics.median(sorted_lat)
        p95 = sorted_lat[int(0.95 * len(sorted_lat)) - 1]

        return {
            "seed": seed,
            "total_requests": total_requests,
            "unique_keys": len(seen_keys),
            "idempotent_replays": replays,
            "primary_billed_calls": primary.billed_calls,
            "secondary_billed_calls": secondary.billed_calls,
            "double_billed_keys": len(double_billed_keys),
            "states": dict(sorted(state_counts.items())),
            "circuit_skips": orch.stats["circuit_skips"],
            "otel_spans": spans_count,
            "p50_ms": round(p50, 2),
            "p95_ms": round(p95, 2),
        }


def render_markdown(res: dict[str, object]) -> str:
    states = res["states"]
    assert isinstance(states, dict)
    lines = [
        "# Chaos Simulation Report",
        "",
        f"Reproducible fault-injection run (`seed={res['seed']}`, `moto` DynamoDB + S3).",
        "",
        "## Headline Safety & Reliability",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Total requests dispatched | {res['total_requests']} |",
        f"| Unique idempotency keys | {res['unique_keys']} |",
        f"| Idempotent replays served (0 extra provider calls) | {res['idempotent_replays']} |",
        f"| Primary paid provider calls | {res['primary_billed_calls']} |",
        f"| Secondary paid provider calls | {res['secondary_billed_calls']} |",
        f"| **Double-billed idempotency keys** | **{res['double_billed_keys']}** |",
        f"| Circuit-breaker fast-skips | {res['circuit_skips']} |",
        f"| OpenTelemetry spans captured | {res['otel_spans']} |",
        f"| Local end-to-end latency (p50 / p95) | {res['p50_ms']} ms / {res['p95_ms']} ms |",
        "",
        "## Final State Breakdown",
        "",
        "| State | Count |",
        "|---|---|",
    ]
    for state, count in states.items():
        lines.append(f"| `{state}` | {count} |")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--check", action="store_true", help="CI mode: verify 0 double bills")
    args = parser.parse_args()

    res = run_simulation(total_requests=args.requests, seed=args.seed)
    report = render_markdown(res)
    if not args.check:
        (ROOT / "CHAOS_REPORT.md").write_text(report, encoding="utf-8")

    print(
        f"chaos_sim: requests={res['total_requests']} unique={res['unique_keys']} "
        f"replays={res['idempotent_replays']} double_bills={res['double_billed_keys']} "
        f"circuit_skips={res['circuit_skips']} p50={res['p50_ms']}ms p95={res['p95_ms']}ms"
    )
    if res["double_billed_keys"] != 0:
        print("FAIL: double billing detected!", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
