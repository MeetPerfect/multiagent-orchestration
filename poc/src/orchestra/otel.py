"""OTLP 导出：把本地 span 送进真实的 OpenTelemetry Collector。

为什么不直接用 opentelemetry-sdk：SDK 的 API 不允许指定 span_id / parent_span_id，
而这里的关键恰恰是**让导出的 id 与本地采集器一致**，否则本地 JSONL 与
Collector 里的链路对不上，跨进程透传也就无从验证。

做法是直接构造 OTLP/HTTP JSON（协议有明文规范），用 urllib POST 过去：
- 零依赖，不把 60MB 的 SDK 拖进一个"零第三方依赖"的 PoC
- ID 完全可控，本地看到的 trace_id 就是 Collector 里看到的那个

字段对齐 OTLP v1.0.0 JSON 映射：traceId/spanId 为 32/16 位小写十六进制，
时间为纳秒字符串，根 span 不写 parentSpanId（空串会被校验器拒绝）。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterable
from typing import Any

from .tracing import Span

SERVICE_NAME = "estuary-orchestra"
SCOPE_NAME = "estuary.orchestra"

# OTLP SpanKind: 1=INTERNAL
SPAN_KIND_INTERNAL = 1


def _attr(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": "" if value is None else str(value)}}


def to_otlp_span(span: Span) -> dict[str, Any]:
    end_ns = span.end_ns or span.start_ns
    item: dict[str, Any] = {
        "traceId": span.trace_id,
        "spanId": span.span_id,
        "name": span.name,
        "kind": SPAN_KIND_INTERNAL,
        "startTimeUnixNano": str(span.start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": [_attr(k, v) for k, v in span.attributes.items() if v is not None],
        "status": {"code": 2 if span.attributes.get("status") == "error" else 1},
    }
    if span.parent_span_id:
        # 根 span 绝不能带空 parentSpanId，Collector 会当成非法 ID
        item["parentSpanId"] = span.parent_span_id
    return item


def build_payload(
    spans: Iterable[Span],
    *,
    service_name: str = SERVICE_NAME,
    extra_resource: dict[str, Any] | None = None,
) -> dict[str, Any]:
    by_trace: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, []).append(to_otlp_span(span))

    resource_attrs = [_attr("service.name", service_name)]
    for k, v in (extra_resource or {}).items():
        resource_attrs.append(_attr(k, v))

    return {
        "resourceSpans": [
            {
                "resource": {"attributes": resource_attrs},
                "scopeSpans": [
                    {
                        "scope": {"name": SCOPE_NAME, "version": "0.1.0"},
                        "spans": items,
                    }
                ],
            }
            for _, items in by_trace.items()
        ]
    }


def export_otlp(
    spans: Iterable[Span],
    *,
    endpoint: str = "http://127.0.0.1:4318",
    timeout_s: float = 10.0,
    service_name: str = SERVICE_NAME,
    extra_resource: dict[str, Any] | None = None,
) -> int:
    """POST 到 Collector 的 /v1/traces，返回 HTTP 状态码。失败抛异常，不静默吞。"""
    span_list = list(spans)
    if not span_list:
        return 0
    payload = build_payload(span_list, service_name=service_name, extra_resource=extra_resource)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    url = endpoint.rstrip("/") + "/v1/traces"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "estuary-otel/0.1",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            resp.read()
            return resp.status
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"OTLP 导出失败 HTTP {exc.code}: {detail}") from exc