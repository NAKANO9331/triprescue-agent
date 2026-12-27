"""追蹤：從收到事件到訂位完成，是同一條 trace，中間跨越佇列也不會斷。

沒設定 OTEL_EXPORTER_OTLP_ENDPOINT 時完全不輸出，成本接近零。
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

_prop = TraceContextTextMapPropagator()


def setup(service: str) -> None:
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    p = TracerProvider(resource=Resource.create({"service.name": service}))
    p.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(p)


def current() -> str | None:
    c: dict[str, str] = {}
    _prop.inject(c)
    return c.get("traceparent")


@contextmanager
def span(name: str, parent: str | None = None, **attrs):
    """屬性只放編號與數量，不放行程內容、信件或地址。"""
    ctx = _prop.extract({"traceparent": parent}) if parent else None
    with trace.get_tracer("triprescue").start_as_current_span(name, context=ctx, record_exception=False,
                                                              set_status_on_exception=False) as s:
        for k, v in attrs.items():
            s.set_attribute(k, v)
        try:
            yield s
        except Exception as e:
            s.set_status(Status(StatusCode.ERROR, type(e).__name__))
            raise
