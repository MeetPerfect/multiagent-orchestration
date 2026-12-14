"""OTLP 导出层测试：协议字段必须严格，错一个字段 Collector 就整批拒收。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.otel import build_payload, export_otlp, to_otlp_span
from orchestra.tracing import Span


def span(name="agent.scanner.step", *, trace="a" * 32, sid="b" * 16, parent="c" * 16, **attrs) -> Span:
    s = Span(
        name=name,
        trace_id=trace,
        span_id=sid,
        parent_span_id=parent,
        start_ns=1_700_000_000_000_000_000,
        attributes=attrs,
    )
    s.end_ns = s.start_ns + 5_000_000
    return s


class TestSpanMapping(unittest.TestCase):
    def test_ids_and_times_are_strings(self):
        item = to_otlp_span(span())
        self.assertEqual(item["traceId"], "a" * 32)
        self.assertEqual(item["spanId"], "b" * 16)
        self.assertEqual(item["parentSpanId"], "c" * 16)
        self.assertEqual(item["startTimeUnixNano"], "1700000000000000000")
        self.assertEqual(item["endTimeUnixNano"], "1700000000005000000")

    def test_root_span_has_no_parent_field(self):
        item = to_otlp_span(span(parent=None))
        self.assertNotIn("parentSpanId", item, "空 parentSpanId 会被 Collector 判为非法 ID")

    def test_attribute_types(self):
        item = to_otlp_span(span(count=3, ratio=0.5, ok=True, label="x"))
        mapped = {a["key"]: a["value"] for a in item["attributes"]}
        self.assertEqual(mapped["count"], {"intValue": "3"})
        self.assertEqual(mapped["ratio"], {"doubleValue": 0.5})
        self.assertEqual(mapped["ok"], {"boolValue": True})
        self.assertEqual(mapped["label"], {"stringValue": "x"})

    def test_none_attributes_dropped(self):
        item = to_otlp_span(span(maybe=None, real="v"))
        keys = [a["key"] for a in item["attributes"]]
        self.assertNotIn("maybe", keys)
        self.assertIn("real", keys)

    def test_error_status_code(self):
        self.assertEqual(to_otlp_span(span(status="error"))["status"]["code"], 2)
        self.assertEqual(to_otlp_span(span(status="ok"))["status"]["code"], 1)


class TestPayload(unittest.TestCase):
    def test_groups_by_trace(self):
        spans = [span(trace="a" * 32), span(trace="a" * 32), span(trace="d" * 32)]
        payload = build_payload(spans)
        self.assertEqual(len(payload["resourceSpans"]), 2)
        sizes = sorted(len(rs["scopeSpans"][0]["spans"]) for rs in payload["resourceSpans"])
        self.assertEqual(sizes, [1, 2])

    def test_resource_has_service_name(self):
        payload = build_payload([span()], service_name="svc-x", extra_resource={"deployment.environment": "dev"})
        attrs = {a["key"]: a["value"] for a in payload["resourceSpans"][0]["resource"]["attributes"]}
        self.assertEqual(attrs["service.name"], {"stringValue": "svc-x"})
        self.assertEqual(attrs["deployment.environment"], {"stringValue": "dev"})

    def test_scope_name_present(self):
        payload = build_payload([span()])
        self.assertEqual(payload["resourceSpans"][0]["scopeSpans"][0]["scope"]["name"], "estuary.orchestra")

    def test_payload_is_json_serializable(self):
        json.dumps(build_payload([span(), span(trace="e" * 32)]), ensure_ascii=False)


class TestExportErrors(unittest.TestCase):
    def test_empty_spans_returns_zero_without_network(self):
        self.assertEqual(export_otlp([], endpoint="http://127.0.0.1:1"), 0)

    def test_unreachable_endpoint_raises(self):
        with self.assertRaises(Exception):
            export_otlp([span()], endpoint="http://127.0.0.1:1", timeout_s=0.5)


class TestRootSpan(unittest.TestCase):
    def test_root_span_uses_collector_ids(self):
        from orchestra.tracing import SpanCollector

        c = SpanCollector()
        c.on_event({"event": "subtask_ok", "span": "agent.scanner.code_scan", "status": "ok"})
        root = c.root_span("orchestrator.fanout", {"agent_role": "orchestrator"})
        self.assertEqual(root.span_id, c.root_span_id)
        self.assertIsNone(root.parent_span_id)
        self.assertEqual(c.spans[0].parent_span_id, c.root_span_id)
        self.assertEqual(len(c.spans), 2)

    def test_root_span_only_once(self):
        from orchestra.tracing import SpanCollector

        c = SpanCollector()
        self.assertIsNotNone(c.root_span())
        self.assertIsNone(c.root_span())
        self.assertEqual(len(c.spans), 1)

    def test_root_span_inherits_upstream_parent(self):
        from orchestra.tracing import SpanCollector, TraceContext

        ctx = TraceContext(trace_id="f" * 32, span_id="9" * 16)
        c = SpanCollector(context=ctx)
        root = c.root_span()
        self.assertEqual(root.parent_span_id, "9" * 16)
        self.assertEqual(to_otlp_span(root)["parentSpanId"], "9" * 16)


if __name__ == "__main__":
    unittest.main()