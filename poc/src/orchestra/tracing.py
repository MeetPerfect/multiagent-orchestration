"""轻量追踪：不依赖 opentelemetry-sdk 也能跑，装了则自动桥接。

span 命名严格按 `agent.{role}.{step}`，与落地 checklist 第 5 节一致；
trace 与 span id 采用 W3C traceparent 的 128/64 位十六进制格式，
后面接真实 OTel 时字段可直接对齐。
"""

from __future__ import annotations

import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _trace_id() -> str:
    return secrets.token_hex(16)


def _span_id() -> str:
    return secrets.token_hex(8)


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_span_id: str | None
    start_ns: int
    attributes: dict[str, Any] = field(default_factory=dict)
    end_ns: int | None = None

    def finish(self) -> None:
        self.end_ns = time.time_ns()

    @property
    def duration_ms(self) -> float:
        end = self.end_ns or time.time_ns()
        return round((end - self.start_ns) / 1_000_000, 1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "parent_span_id": self.parent_span_id,
            "duration_ms": self.duration_ms,
            "attributes": self.attributes,
        }


class SpanCollector:
    """把事件流收集成 span，可落 JSONL 供离线分析。"""

    def __init__(self, out_path: str | os.PathLike | None = None) -> None:
        self.spans: list[Span] = []
        self.trace_id = _trace_id()
        self.root_span_id = _span_id()
        self._out = Path(out_path) if out_path else None

    def _emit(self, span: Span) -> None:
        span.finish()
        self.spans.append(span)
        if self._out:
            self._out.parent.mkdir(parents=True, exist_ok=True)
            with self._out.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(span.to_dict(), ensure_ascii=False) + "\n")

    def on_event(self, event: dict[str, Any]) -> None:
        attrs = {k: v for k, v in event.items() if k not in ("event", "span")}
        span = Span(
            name=event.get("span", "agent.unknown.step"),
            trace_id=self.trace_id,
            span_id=_span_id(),
            parent_span_id=self.root_span_id,
            start_ns=time.time_ns() - int(event.get("elapsed_ms", 0)) * 1_000_000,
            attributes={"event": event.get("event"), **attrs},
        )
        self._emit(span)

    def summary(self) -> dict[str, Any]:
        by_name: dict[str, list[float]] = {}
        for s in self.spans:
            by_name.setdefault(s.name, []).append(s.duration_ms)
        return {
            "trace_id": self.trace_id,
            "span_count": len(self.spans),
            "per_span_avg_ms": {k: round(sum(v) / len(v), 1) for k, v in by_name.items()},
        }

    # 可选：装了 OTel 就把同一批 span 再导一份出去
    def export_otel(self) -> bool:
        try:
            from opentelemetry import trace  # noqa: F401
        except ModuleNotFoundError:
            return False
        tracer = trace.get_tracer("orchestra")
        for s in self.spans:
            with tracer.start_as_current_span(s.name) as span:
                for k, v in s.attributes.items():
                    if isinstance(v, (str, int, float, bool)):
                        span.set_attribute(k, v)
        return True


def traceparent(trace_id: str, span_id: str, sampled: bool = True) -> str:
    """构造透传给下游的 traceparent 头。"""
    flags = "01" if sampled else "00"
    return f"00-{trace_id}-{span_id}-{flags}"