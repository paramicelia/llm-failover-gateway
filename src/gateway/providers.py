from __future__ import annotations

import json
import time
from typing import Any, Protocol

import httpx

from gateway.models import GenerateRequest, StructuredAnswer


class ProviderError(RuntimeError):
    code: str = "provider_error"


class ProviderRateLimitError(ProviderError):
    """HTTP 429 before provider accepted billing; safe to fail over."""

    code = "rate_limit_429"


class ProviderUnavailableError(ProviderError):
    """HTTP 503 / connect timeout before request accepted; safe to fail over."""

    code = "provider_unavailable_503"


class ProviderSchemaError(ProviderError):
    """Provider returned invalid JSON or failed schema validation."""

    code = "invalid_schema"


class ProviderOutcomeUnknownError(ProviderError):
    """Read timeout or dropped connection after send: provider may have billed.

    CRITICAL SAFETY INVARIANT: Never automatically resubmit to another paid provider.
    """

    code = "outcome_unknown_timeout"


class LLMProvider(Protocol):
    name: str
    is_paid: bool

    def invoke(self, req: GenerateRequest) -> dict[str, Any]: ...


class SimulatedProvider:
    """Deterministic or fault-injectable provider used for chaos tests and live demos."""

    is_paid: bool = True

    def __init__(
        self,
        name: str,
        default_mode: str = "ok",
        latency_ms: float = 0.0,
    ) -> None:
        self.name = name
        self.default_mode = default_mode
        self.latency_ms = latency_ms
        self.calls: int = 0
        self.billed_calls: int = 0
        self.billed_keys: list[str] = []

    def invoke(self, req: GenerateRequest, idempotency_key: str = "") -> dict[str, Any]:
        self.calls += 1
        if self.latency_ms > 0:
            time.sleep(self.latency_ms / 1000.0)

        mode = self._resolve_mode(req.simulate_fault)
        if mode == "rate_limit":
            raise ProviderRateLimitError(f"{self.name}: HTTP 429 rate limited")
        if mode == "unavailable":
            raise ProviderUnavailableError(f"{self.name}: HTTP 503 service unavailable")
        if mode == "timeout_unknown":
            # Worst-case billing hazard: provider processed & billed, then dropped response.
            self.billed_calls += 1
            if idempotency_key:
                self.billed_keys.append(idempotency_key)
            raise ProviderOutcomeUnknownError(f"{self.name}: read timeout after request dispatch")
        if mode == "invalid_schema":
            self.billed_calls += 1
            if idempotency_key:
                self.billed_keys.append(idempotency_key)
            return {"unexpected": "missing required fields"}

        self.billed_calls += 1
        if idempotency_key:
            self.billed_keys.append(idempotency_key)
        snippet = req.prompt.strip()[:120]
        return {
            "summary": f"[{self.name}] Processed ({req.model_tier}): {snippet}",
            "confidence": 0.92 if self.name == "primary" else 0.87,
            "category": req.metadata.get("category", "general"),
            "deterministic_fallback": False,
        }

    def _resolve_mode(self, simulate_fault: str | None) -> str:
        if not simulate_fault:
            return self.default_mode
        # Supports scoped faults like "primary:rate_limit" or "all:unavailable"
        for token in simulate_fault.split(","):
            token = token.strip()
            if ":" in token:
                target, mode = token.split(":", 1)
                if target in (self.name, "all"):
                    return mode
            elif self.name == "primary":
                return token
        return self.default_mode


class OpenAICompatibleProvider:
    """Optional real HTTP provider with strict connect vs read timeout separation."""

    is_paid: bool = True

    def __init__(
        self,
        name: str,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "gpt-4o-mini",
        connect_timeout_s: float = 1.5,
        read_timeout_s: float = 12.0,
    ) -> None:
        self.name = name
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = httpx.Timeout(
            connect=connect_timeout_s,
            read=read_timeout_s,
            write=5.0,
            pool=5.0,
        )

    def invoke(self, req: GenerateRequest, idempotency_key: str = "") -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        payload = {
            "model": self.model,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "Return JSON with keys: summary (str), confidence (0..1 float), "
                        "category (str), deterministic_fallback (false)."
                    ),
                },
                {"role": "user", "content": req.prompt},
            ],
        }
        try:
            with httpx.Client(timeout=self.timeout) as client:
                resp = client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.ConnectTimeout as exc:
            raise ProviderUnavailableError(f"{self.name}: connect timeout") from exc
        except httpx.ConnectError as exc:
            raise ProviderUnavailableError(f"{self.name}: connect error") from exc
        except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
            raise ProviderOutcomeUnknownError(f"{self.name}: read timeout after send") from exc

        if resp.status_code == 429:
            raise ProviderRateLimitError(f"{self.name}: HTTP 429")
        if resp.status_code >= 500:
            raise ProviderUnavailableError(f"{self.name}: HTTP {resp.status_code}")
        resp.raise_for_status()
        content = resp.json()["choices"][0]["message"]["content"]
        try:
            return json.loads(content)
        except json.JSONDecodeError as exc:
            raise ProviderSchemaError(f"{self.name}: non-JSON response") from exc


class DeterministicFallbackProvider:
    """Guaranteed $0, sub-millisecond structured fallback."""

    name: str = "deterministic_fallback"
    is_paid: bool = False

    def generate(self, req: GenerateRequest, reason: str) -> StructuredAnswer:
        snippet = req.prompt.strip()[:100]
        return StructuredAnswer(
            summary=f"Safe deterministic response ({reason}): {snippet}",
            confidence=0.5,
            category=req.metadata.get("category", "fallback"),
            deterministic_fallback=True,
        )
