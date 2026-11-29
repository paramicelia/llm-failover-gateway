#!/usr/bin/env python3
"""Live end-to-end smoke test against a deployed AWS API Gateway URL."""

from __future__ import annotations

import sys
import uuid

import httpx


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/smoke_live.py <API_BASE_URL>", file=sys.stderr)
        return 2

    base = sys.argv[1].rstrip("/")
    with httpx.Client(timeout=15.0) as client:
        # 1. Health
        r = client.get(f"{base}/health")
        assert r.status_code == 200, f"health failed: {r.status_code} {r.text}"
        print("[OK] GET /health ->", r.json())

        # 2. Idempotent generate + replay
        key = f"smoke-{uuid.uuid4().hex[:12]}"
        payload = {"prompt": "Smoke test payment-safe generation"}
        r1 = client.post(f"{base}/v1/generate", headers={"Idempotency-Key": key}, json=payload)
        assert r1.status_code == 200, f"generate failed: {r1.status_code} {r1.text}"
        b1 = r1.json()
        assert b1["state"] == "SUCCEEDED" and b1["idempotent_replay"] is False
        print("[OK] POST /v1/generate ->", b1["job_id"], b1["provider_used"])

        r2 = client.post(f"{base}/v1/generate", headers={"Idempotency-Key": key}, json=payload)
        assert r2.status_code == 200 and r2.json()["idempotent_replay"] is True
        print("[OK] Idempotent replay verified (0 extra provider calls)")

        # 3. 409 Conflict on key reuse with different payload
        r_conf = client.post(
            f"{base}/v1/generate",
            headers={"Idempotency-Key": key},
            json={"prompt": "Tampered payload"},
        )
        assert r_conf.status_code == 409, f"expected 409, got {r_conf.status_code}"
        print("[OK] 409 Conflict verified on mismatched payload")

        # 4. UNKNOWN_OUTCOME billing-safety hold
        unk_key = f"smoke-unk-{uuid.uuid4().hex[:10]}"
        r_unk = client.post(
            f"{base}/v1/generate",
            headers={"Idempotency-Key": unk_key},
            json={"prompt": "Timeout safety test", "simulate_fault": "primary:timeout_unknown"},
        )
        assert r_unk.status_code == 200 and r_unk.json()["billing_safety_hold"] is True
        print("[OK] UNKNOWN_OUTCOME billing safety hold verified")

    print("ALL LIVE SMOKE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
