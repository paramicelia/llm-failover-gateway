from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


def build_tracer(
    service_name: str = "llm-failover-gateway",
    capture_in_memory: bool = True,
) -> tuple[trace.Tracer, InMemorySpanExporter | None]:
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    exporter: InMemorySpanExporter | None = None
    if capture_in_memory:
        exporter = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider.get_tracer(service_name), exporter


def log_event(event: str, **fields: Any) -> None:
    record = {
        "ts": datetime.now(UTC).isoformat(),
        "event": event,
        **fields,
    }
    sys.stdout.write(json.dumps(record, default=str) + "\n")
    sys.stdout.flush()
