"""轻量追踪：不依赖 opentelemetry-sdk 也能跑，装了则自动桥接。

span 命名严格按 `agent.{role}.{step}`，与落地 checklist 第 5 节一致；
trace 与 span id 采用 W3C traceparent 的 128/64 位十六进制格式，
后面接真实 OTel 时字段可直接对齐。
"""

from __future__ import annotations

import json
import os
import re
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

    def __init__(
        self,
        out_path: str | os.PathLike | None = None,
        context: TraceContext | None = None,
    ) -> None:
        # 传 context 表示"本进程是上游链路的一环"：沿用上游 trace_id，
        # 本进程的 root span 把上游 span 当父亲，跨进程调用才串得起来
        self.spans: list[Span] = []
        self.trace_id = context.trace_id if context else _trace_id()
        self.root_span_id = _span_id()
        self.parent_span_id = context.span_id if context else None
        self._out = Path(out_path) if out_path else None
        self._root_start_ns = time.time_ns()
        self._root_emitted = False

    def begin_trace(self, parent: TraceContext | None = None) -> str:
        """开一条新 trace，并返回其 trace_id。

        一个进程里跑多次 run 时必须各开一条：复用同一个 trace_id 的话，
        Collector 侧看到的是"一个几小时长、内部互相穿插的 trace"，
        既没法按 run 下钻，也没法按单次运行算延迟。
        """
        self.trace_id = parent.trace_id if parent else _trace_id()
        self.root_span_id = _span_id()
        self.parent_span_id = parent.span_id if parent else None
        self._root_start_ns = time.time_ns()
        self._root_emitted = False
        return self.trace_id

    def root_span(self, name: str = "orchestrator.fanout", attributes: dict[str, Any] | None = None) -> Span | None:
        """收尾时补发根 span。

        不补的话，子 span 的 parentSpanId 指向一个 Collector 里不存在的 id，
        链路在图上是断头（Jaeger/Tempo 会报 missing parent）。
        """
        if self._root_emitted:
            return None
        self._root_emitted = True
        span = Span(
            name=name,
            trace_id=self.trace_id,
            span_id=self.root_span_id,
            parent_span_id=self.parent_span_id,
            start_ns=self._root_start_ns,
            attributes=dict(attributes or {}),
        )
        self._emit(span)
        return span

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
            parent_span_id=self.parent_span_id or self.root_span_id,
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
            from opentelemetry import trace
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

# ---------------------------------------------------------------------------
# W3C traceparent 透传：MQ / HTTP 跨进程场景用
# ---------------------------------------------------------------------------
TRACEPARENT_RE = re.compile(
    r"^(?P<version>[0-9a-f]{2})-(?P<trace_id>[0-9a-f]{32})-(?P<span_id>[0-9a-f]{16})-(?P<flags>[0-9a-f]{2})$"
)


class InvalidTraceparent(ValueError):
    pass


@dataclass
class TraceContext:
    """从 traceparent 里解出来的上游上下文。

    span_id 是**上游自己那个 span** 的 id，对本端来说就是 parent_span_id。
    """

    trace_id: str
    span_id: str
    sampled: bool = True
    tracestate: str | None = None

    def header(self) -> str:
        return traceparent(self.trace_id, self.span_id, self.sampled)


def parse_traceparent(header: str | None, tracestate: str | None = None) -> TraceContext | None:
    """解析 traceparent。None 表示没有上下文（本端新起一条 trace）。

    按 W3C 规范校验：格式必须匹配、trace_id 与 span_id 不能全零；
    版本非 00 时仍按 00 的字段布局解析（规范要求向前兼容，不能直接丢）。
    """
    if not header:
        return None
    m = TRACEPARENT_RE.match(header.strip().lower())
    if not m:
        raise InvalidTraceparent(f"traceparent 格式非法: {header!r}")
    trace_id = m.group("trace_id")
    span_id = m.group("span_id")
    if set(trace_id) == {"0"} or set(span_id) == {"0"}:
        raise InvalidTraceparent("trace_id/span_id 不能全为 0")
    return TraceContext(
        trace_id=trace_id,
        span_id=span_id,
        sampled=bool(int(m.group("flags"), 16) & 0x01),
        tracestate=tracestate,
    )
