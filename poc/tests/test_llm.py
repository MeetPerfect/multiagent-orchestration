"""真实模型适配层测试：用桩传输，不打网络。"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import AgentOutput
from orchestra.budget import Budget, BudgetLimits
from orchestra.errors import BudgetExceeded, FatalError, RetryableError
from orchestra.llm import LLMAgent, OpenAICompatClient, parse_structured
from orchestra.models import Subtask, SubtaskKind


def ok_body(content: str, total_tokens: int = 123) -> bytes:
    return json.dumps(
        {
            "choices": [{"message": {"content": content}}],
            "usage": {"total_tokens": total_tokens},
        }
    ).encode()


class TestParseStructured(unittest.TestCase):
    def test_plain_text_fallback(self):
        summary, findings = parse_structured("就是一段话")
        self.assertEqual(summary, "就是一段话")
        self.assertEqual(findings, [])

    def test_json_object(self):
        raw = json.dumps(
            {
                "summary": "结论",
                "findings": [
                    {"key": "port", "value": "8080", "confidence": 0.9},
                    {"key": "bad"},
                ],
            },
            ensure_ascii=False,
        )
        summary, findings = parse_structured(raw)
        self.assertEqual(summary, "结论")
        self.assertEqual(findings, [{"key": "port", "value": "8080", "confidence": 0.9}])

    def test_fenced_json(self):
        raw = '```json\n{"summary": "包了围栏", "findings": []}\n```'
        summary, _ = parse_structured(raw)
        self.assertEqual(summary, "包了围栏")

    def test_bad_confidence_defaults(self):
        raw = json.dumps({"summary": "s", "findings": [{"key": "k", "value": "v", "confidence": "高"}]})
        _, findings = parse_structured(raw)
        self.assertEqual(findings[0]["confidence"], 1.0)

    def test_json_array_falls_back_to_text(self):
        summary, findings = parse_structured('[1, 2, 3]')
        self.assertEqual(summary, "[1, 2, 3]")
        self.assertEqual(findings, [])


class TestClient(unittest.IsolatedAsyncioTestCase):
    def make(self, status: int, body: bytes, **kw) -> OpenAICompatClient:
        def transport(url, headers, payload, timeout):
            self.last_headers = headers
            self.last_payload = json.loads(payload)
            return status, body

        return OpenAICompatClient(api_key="sk-test", model="m", transport=transport, **kw)

    async def test_success_and_headers(self):
        client = self.make(200, ok_body('{"summary":"s"}'))
        data = await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(data["usage"]["total_tokens"], 123)
        self.assertEqual(self.last_headers["Authorization"], "Bearer sk-test")
        self.assertEqual(self.last_payload["model"], "m")
        self.assertEqual(self.last_payload["response_format"], {"type": "json_object"})

    async def test_sends_explicit_user_agent(self):
        # 部分中转会拦掉默认的 Python-urllib UA，必须显式给一个
        client = self.make(200, ok_body('{"summary":"s"}'))
        await client.complete([{"role": "user", "content": "hi"}])
        ua = self.last_headers["User-Agent"]
        self.assertTrue(ua)
        self.assertNotIn("python-urllib", ua.lower())

    async def test_user_agent_is_configurable(self):
        client = self.make(200, ok_body('{"summary":"s"}'), user_agent="my-gateway/2.0")
        await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(self.last_headers["User-Agent"], "my-gateway/2.0")

    async def test_429_is_retryable(self):
        client = self.make(429, b'{"error":{"message":"rate limited"}}')
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([])
        self.assertEqual(ctx.exception.code, "HTTP_429")

    async def test_500_is_retryable(self):
        client = self.make(500, b"oops")
        with self.assertRaises(RetryableError):
            await client.complete([])

    async def test_401_is_fatal(self):
        client = self.make(401, b'{"error":{"message":"bad key"}}')
        with self.assertRaises(FatalError) as ctx:
            await client.complete([])
        self.assertEqual(ctx.exception.code, "HTTP_401")

    async def test_400_is_fatal(self):
        client = self.make(400, b'{"error":{"message":"bad param"}}')
        with self.assertRaises(FatalError):
            await client.complete([])

    async def test_bad_json_is_retryable(self):
        client = self.make(200, b"not json")
        with self.assertRaises(RetryableError):
            await client.complete([])

    async def test_relay_block_page_is_retryable(self):
        # 中转的软拦截：HTTP 200 + 反蒸馏声明 + 全零 usage
        junk = ok_body("本站已经开启了反蒸馏措施，请不要进行蒸馏。", total_tokens=0)
        client = self.make(200, junk)
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([])
        self.assertEqual(ctx.exception.code, "RELAY_BLOCKED")

    async def test_zero_usage_marks_blocked(self):
        # 没有拦截文案但 token 全零，说明请求没落到模型上
        client = self.make(200, ok_body("正常但空的回答", total_tokens=0))
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([])
        self.assertEqual(ctx.exception.code, "RELAY_BLOCKED")

    async def test_normal_zero_findings_still_passes(self):
        client = self.make(200, ok_body('{"summary":"无问题","findings":[]}', total_tokens=2100))
        data = await client.complete([])
        self.assertEqual(data["usage"]["total_tokens"], 2100)


class TestLLMAgent(unittest.IsolatedAsyncioTestCase):
    def agent(self, status=200, body=None):
        def transport(url, headers, payload, timeout):
            return status, body if body is not None else ok_body(
                json.dumps({"summary": "子任务完成", "findings": [{"key": "k", "value": "v"}]},
                           ensure_ascii=False),
                total_tokens=321,
            )

        client = OpenAICompatClient(api_key="k", model="m", transport=transport)
        return LLMAgent(role="researcher", client=client, system_prompt="你是研究员")

    async def test_run_returns_findings_and_tokens(self):
        agent = self.agent()
        st = Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="查点东西")
        budget = Budget(BudgetLimits(tokens=1_000, seconds=5))
        out: AgentOutput = await agent.run(st, budget)
        self.assertEqual(out.text, "子任务完成")
        self.assertEqual(out.tokens, 321)
        self.assertEqual(budget.tokens_used, 321)
        self.assertEqual(out.findings[0]["key"], "k")

    async def test_budget_overflow_propagates(self):
        agent = self.agent()
        st = Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="x")
        budget = Budget(BudgetLimits(tokens=100, seconds=5))
        with self.assertRaises(BudgetExceeded):
            await agent.run(st, budget)

    async def test_error_mapping_survives_retry_layer(self):
        agent = self.agent(429, b'{"error":{"message":"slow down"}}')
        st = Subtask(id="s1", kind=SubtaskKind.RESEARCH, input="x")
        with self.assertRaises(RetryableError):
            await agent.run(st, Budget())



class TestMaxTokens(unittest.IsolatedAsyncioTestCase):
    def make_agent(self, seen):
        def transport(url, headers, payload, timeout):
            seen["payload"] = json.loads(payload)
            seen["calls"] = seen.get("calls", 0) + 1
            return 200, ok_body(json.dumps({"summary": "s", "findings": []}), total_tokens=10)

        client = OpenAICompatClient(api_key="sk-test", model="m", transport=transport)
        return LLMAgent(role="r", client=client, system_prompt="sys", max_output_tokens=500)

    async def test_max_tokens_capped_by_remaining_budget(self):
        seen = {}
        agent = self.make_agent(seen)
        budget = Budget(BudgetLimits(tokens=300, seconds=5))
        await agent.run(Subtask(id="s", kind=SubtaskKind.RESEARCH, input="x"), budget)
        self.assertEqual(seen["payload"]["max_tokens"], 300)

    async def test_max_tokens_uses_config_when_budget_is_larger(self):
        seen = {}
        agent = self.make_agent(seen)
        budget = Budget(BudgetLimits(tokens=10_000, seconds=5))
        await agent.run(Subtask(id="s", kind=SubtaskKind.RESEARCH, input="x"), budget)
        self.assertEqual(seen["payload"]["max_tokens"], 500)

    async def test_exhausted_budget_does_not_call_model(self):
        seen = {}
        agent = self.make_agent(seen)
        budget = Budget(BudgetLimits(tokens=100, seconds=5))
        budget.tokens_used = 100
        with self.assertRaises(BudgetExceeded):
            await agent.run(Subtask(id="s", kind=SubtaskKind.RESEARCH, input="x"), budget)
        self.assertEqual(seen.get("calls", 0), 0)

if __name__ == "__main__":
    unittest.main()