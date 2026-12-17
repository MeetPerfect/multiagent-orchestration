"""跨进程 traceparent 透传测试：真起子进程消费，验证不丢链路。

为什么必须用子进程：同进程内传对象测不出序列化/落盘/重读这类丢失点，
而生产上父 span 断链几乎都发生在这几处。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.mq import SQLiteQueue
from orchestra.tracing import (
    InvalidTraceparent,
    SpanCollector,
    parse_traceparent,
    traceparent,
)


def run_worker(queue: str, spans: str, *, max_n: int, topic: str = "scan", extra: list[str] | None = None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    cmd = [
        sys.executable, "-m", "orchestra.worker",
        "--queue", queue, "--topic", topic, "--spans", spans, "--max", str(max_n),
    ] + (extra or [])
    return subprocess.run(cmd, check=False, capture_output=True, text=True, env=env, timeout=120)


def read_spans(path: str) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


class TestParseTraceparent(unittest.TestCase):
    def test_roundtrip(self):
        ctx = parse_traceparent(traceparent("a" * 32, "b" * 16))
        self.assertEqual(ctx.trace_id, "a" * 32)
        self.assertEqual(ctx.span_id, "b" * 16)
        self.assertTrue(ctx.sampled)

    def test_unsampled_flag(self):
        ctx = parse_traceparent(traceparent("a" * 32, "b" * 16, sampled=False))
        self.assertFalse(ctx.sampled)

    def test_missing_returns_none(self):
        self.assertIsNone(parse_traceparent(None))
        self.assertIsNone(parse_traceparent(""))

    def test_malformed_raises(self):
        for bad in ["00-abc-def-01", "00-" + "a" * 32 + "-" + "b" * 16, "garbage", "00-" + "a" * 31 + "-" + "b" * 16 + "-01"]:
            with self.assertRaises(InvalidTraceparent):
                parse_traceparent(bad)

    def test_all_zero_ids_rejected(self):
        with self.assertRaises(InvalidTraceparent):
            parse_traceparent("00-" + "0" * 32 + "-" + "b" * 16 + "-01")
        with self.assertRaises(InvalidTraceparent):
            parse_traceparent("00-" + "a" * 32 + "-" + "0" * 16 + "-01")

    def test_future_version_parsed(self):
        # 规范要求：版本不认识也要按 00 的布局解析，不能直接丢
        ctx = parse_traceparent("ff-" + "a" * 32 + "-" + "b" * 16 + "-01")
        self.assertEqual(ctx.trace_id, "a" * 32)

    def test_uppercase_normalized(self):
        ctx = parse_traceparent("00-" + "A" * 32 + "-" + "B" * 16 + "-01")
        self.assertEqual(ctx.trace_id, "a" * 32)


class TestQueueHeaders(unittest.TestCase):
    def test_headers_survive_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = SQLiteQueue(str(Path(tmp) / "q.db"))
            header = traceparent("c" * 32, "d" * 16)
            q.publish("t", {"task_id": "x"}, {"traceparent": header, "tracestate": "k=v"})
            q.close()

            reopened = SQLiteQueue(str(Path(tmp) / "q.db"))
            msg = reopened.consume("t")
            self.assertEqual(msg.traceparent(), header)
            self.assertEqual(msg.tracestate(), "k=v")
            reopened.close()

    def test_requeue_keeps_headers_and_bumps_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = SQLiteQueue(str(Path(tmp) / "q.db"))
            header = traceparent("e" * 32, "f" * 16)
            q.publish("t", {"task_id": "x"}, {"traceparent": header})
            first = q.consume("t")
            q.nack(first.id, requeue=True)
            second = q.consume("t")
            self.assertEqual(second.traceparent(), header)
            self.assertEqual(second.attempts, 2)
            q.close()

    def test_visibility_timeout_redelivers(self):
        with tempfile.TemporaryDirectory() as tmp:
            q = SQLiteQueue(str(Path(tmp) / "q.db"))
            q.publish("t", {"task_id": "x"}, {"traceparent": traceparent("1" * 32, "2" * 16)})
            q.consume("t", visibility_s=0.0)
            again = q.consume("t")
            self.assertIsNotNone(again)
            self.assertEqual(again.attempts, 2)
            q.close()


class TestCrossProcessPropagation(unittest.TestCase):
    def test_child_span_joins_parent_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = str(Path(tmp) / "q.db")
            spans = str(Path(tmp) / "spans.jsonl")
            producer = SpanCollector(str(Path(tmp) / "producer.jsonl"))
            header = traceparent(producer.trace_id, producer.root_span_id)

            q = SQLiteQueue(queue)
            for i in range(3):
                q.publish("scan", {"task_id": f"t{i}"}, {"traceparent": header})
            q.close()

            proc = run_worker(queue, spans, max_n=3)
            self.assertEqual(proc.returncode, 0, proc.stderr)

            child = read_spans(spans)
            self.assertEqual(len(child), 3)
            for span in child:
                self.assertEqual(span["trace_id"], producer.trace_id, "跨进程后 trace_id 必须一致")
                self.assertEqual(span["parent_span_id"], producer.root_span_id, "父 span 必须指向上游")
                self.assertEqual(span["name"], "agent.scanner.scan")
                self.assertNotEqual(span["span_id"], producer.root_span_id)

    def test_retry_keeps_same_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = str(Path(tmp) / "q.db")
            spans = str(Path(tmp) / "spans.jsonl")
            producer = SpanCollector()
            header = traceparent(producer.trace_id, producer.root_span_id)

            q = SQLiteQueue(queue)
            q.publish("scan", {"task_id": "retry-me", "fail_with": "boom"}, {"traceparent": header})
            q.close()

            proc = run_worker(queue, spans, max_n=5)
            self.assertEqual(proc.returncode, 0, proc.stderr)

            attempts = read_spans(spans)
            self.assertEqual([a["attributes"]["messaging.delivery_attempt"] for a in attempts], [1, 2, 3])
            for span in attempts:
                self.assertEqual(span["trace_id"], producer.trace_id)
                self.assertEqual(span["parent_span_id"], producer.root_span_id)

            q2 = SQLiteQueue(queue)
            self.assertEqual(q2.stats("scan").get("dead"), 1)
            dead = q2.dead_letters("scan")
            self.assertEqual(dead[0].traceparent(), header, "死信必须保留链路头，便于关联排查")
            q2.close()

    def test_missing_header_starts_new_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = str(Path(tmp) / "q.db")
            spans = str(Path(tmp) / "spans.jsonl")
            q = SQLiteQueue(queue)
            q.publish("scan", {"task_id": "no-header"})
            q.close()

            proc = run_worker(queue, spans, max_n=1)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            span = read_spans(spans)[0]
            self.assertIsNone(span["parent_span_id"])
            self.assertEqual(len(span["trace_id"]), 32)
            self.assertNotIn("trace.invalid_parent", span["attributes"])

    def test_malformed_header_marked_but_not_dropped(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = str(Path(tmp) / "q.db")
            spans = str(Path(tmp) / "spans.jsonl")
            q = SQLiteQueue(queue)
            q.publish("scan", {"task_id": "bad"}, {"traceparent": "not-a-traceparent"})
            q.close()

            proc = run_worker(queue, spans, max_n=1)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            span = read_spans(spans)[0]
            self.assertIsNone(span["parent_span_id"])
            self.assertTrue(span["attributes"]["trace.invalid_parent"])
            self.assertIn("trace.invalid_reason", span["attributes"])
            # 脏头部不能导致消息被丢弃
            q2 = SQLiteQueue(queue)
            self.assertEqual(q2.stats("scan"), {})
            q2.close()


class TestProducerSideCollector(unittest.TestCase):
    def test_collector_continues_upstream_trace(self):
        upstream = parse_traceparent(traceparent("9" * 32, "8" * 16))
        collector = SpanCollector(context=upstream)
        collector.on_event({"event": "subtask", "span": "agent.coder.step"})
        span = collector.spans[0]
        self.assertEqual(span.trace_id, "9" * 32)
        self.assertIsNotNone(span.parent_span_id)

    def test_collector_without_context_starts_own_trace(self):
        collector = SpanCollector()
        collector.on_event({"event": "x", "span": "agent.a.b"})
        self.assertEqual(len(collector.trace_id), 32)


class TestDispatcher(unittest.TestCase):
    def make_subtasks(self, n: int):
        from orchestra.models import Subtask, SubtaskKind

        return [
            Subtask(id=f"shard-{i + 1}", kind=SubtaskKind.CODE_SCAN, input="x", role="scanner")
            for i in range(n)
        ]

    def test_dispatcher_publishes_with_traceparent_and_collects(self):
        import asyncio

        from orchestra.dispatch import DispatchConfig, MQDispatcher

        with tempfile.TemporaryDirectory() as tmp:
            queue = str(Path(tmp) / "q.db")
            spans = str(Path(tmp) / "spans.jsonl")

            q = SQLiteQueue(queue)
            dispatcher = MQDispatcher(q, config=DispatchConfig(task_topic="scan", result_topic="res", timeout_s=60))
            subtasks = self.make_subtasks(2)
            dispatcher.publish(subtasks)
            q.close()

            proc = run_worker(queue, spans, max_n=2, extra=["--result-topic", "res"])
            self.assertEqual(proc.returncode, 0, proc.stderr)

            q2 = SQLiteQueue(queue)
            dispatcher.queue = q2
            report = asyncio.run(dispatcher.run("t", subtasks))
            q2.close()

            self.assertEqual(report.trace_id, dispatcher.trace_id)
            self.assertEqual(report.missing, [])
            self.assertEqual([r.subtask_id for r in report.results], ["shard-1", "shard-2"])
            self.assertTrue(all(r.status.value == "ok" for r in report.results))

            child = read_spans(spans)
            self.assertEqual({s["trace_id"] for s in child}, {dispatcher.trace_id})
            self.assertEqual({s["parent_span_id"] for s in child}, {dispatcher.submitter_span_id})

    def test_dispatcher_reports_missing_on_timeout(self):
        import asyncio

        from orchestra.dispatch import DispatchConfig, MQDispatcher

        with tempfile.TemporaryDirectory() as tmp:
            q = SQLiteQueue(str(Path(tmp) / "q.db"))
            dispatcher = MQDispatcher(q, config=DispatchConfig(timeout_s=0.2, poll_s=0.01))
            report = asyncio.run(dispatcher.run("t", self.make_subtasks(2)))
            q.close()
            self.assertEqual(sorted(report.missing), ["shard-1", "shard-2"])
            self.assertEqual(report.status.value, "degraded")

    def test_dispatcher_empty_subtasks_short_circuits(self):
        import asyncio

        from orchestra.dispatch import MQDispatcher

        with tempfile.TemporaryDirectory() as tmp:
            q = SQLiteQueue(str(Path(tmp) / "q.db"))
            report = asyncio.run(MQDispatcher(q).run("t", []))
            q.close()
            self.assertEqual(report.results, [])
            self.assertEqual(report.missing, [])


if __name__ == "__main__":
    unittest.main()