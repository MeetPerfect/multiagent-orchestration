"""预算与重试的边界：Retry-After、剩余墙钟与单次调用 timeout 的耦合。

这三条的共同点是只管"事后记账"拦不住故障：token 拦得住、时间拦不住；
服务端说等 30 秒我们按 1 秒重试，只会把配额烧得更快。
"""

from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.budget import Budget, BudgetLimits
from orchestra.errors import BudgetExceeded, RetryableError
from orchestra.llm import LLMAgent, OpenAICompatClient, parse_retry_after
from orchestra.models import Subtask, SubtaskKind
from orchestra.retry import RetryPolicy, call_with_retry


def ok_body(text: str = "s", tokens: int = 10) -> bytes:
    return json.dumps(
        {
            "choices": [{"message": {"content": json.dumps({"summary": text, "findings": []})}}],
            "usage": {"total_tokens": tokens},
        },
        ensure_ascii=False,
    ).encode()


class TestRetryAfter(unittest.TestCase):
    def test_server_value_overrides_backoff(self):
        sleeps: list[float] = []
        calls = {"n": 0}

        async def fn():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RetryableError("限流", code="HTTP_429", retry_after_s=7.0)
            return "ok"

        async def fake_sleep(s):
            sleeps.append(s)

        asyncio.run(
            call_with_retry(
                fn,
                RetryPolicy(max_attempts=3, initial_s=1.0, factor=2.0, jitter=False),
                sleep=fake_sleep,
            )
        )
        # 不按自己的曲线走 1.0，而是听服务端的 7.0
        self.assertEqual(sleeps, [7.0])

    def test_backoff_used_when_no_server_hint(self):
        sleeps: list[float] = []
        calls = {"n": 0}

        async def fn():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RetryableError("503", code="HTTP_503")
            return "ok"

        async def fake_sleep(s):
            sleeps.append(s)

        asyncio.run(
            call_with_retry(
                fn,
                RetryPolicy(max_attempts=3, initial_s=1.0, factor=2.0, jitter=False),
                sleep=fake_sleep,
            )
        )
        self.assertEqual(sleeps, [1.0])

    def test_no_wait_beyond_remaining_wall_clock(self):
        """剩余 2 秒、服务端要求等 30 秒：直接失败，别把墙钟耗在注定超时的等待上。"""

        async def fn():
            raise RetryableError("限流", code="HTTP_429", retry_after_s=30.0)

        async def fake_sleep(_s):  # pragma: no cover - 不该被调用
            raise AssertionError("不应进入 sleep")

        with self.assertRaises(RetryableError):
            asyncio.run(
                call_with_retry(
                    fn,
                    RetryPolicy(max_attempts=3, initial_s=0.0, jitter=False),
                    sleep=fake_sleep,
                    remaining_s=lambda: 2.0,
                )
            )

    def test_waits_when_remaining_is_enough(self):
        slept: list[float] = []
        calls = {"n": 0}

        async def fn():
            calls["n"] += 1
            if calls["n"] == 1:
                raise RetryableError("限流", code="HTTP_429", retry_after_s=1.0)
            return "ok"

        async def fake_sleep(s):
            slept.append(s)

        asyncio.run(
            call_with_retry(
                fn,
                RetryPolicy(max_attempts=3, initial_s=0.0, jitter=False),
                sleep=fake_sleep,
                remaining_s=lambda: 10.0,
            )
        )
        self.assertEqual(slept, [1.0])


class TestRetryAfterParsing(unittest.TestCase):
    def test_seconds(self):
        self.assertEqual(parse_retry_after("30"), 30.0)
        self.assertEqual(parse_retry_after(" 2.5 "), 2.5)

    def test_http_date_converted_with_now(self):
        # HTTP-date 按注入的 now 换算剩余秒数；过去的时间视为立即可重试
        now = 1760844430.0  # 2025-10-19T03:27:10Z
        self.assertAlmostEqual(
            parse_retry_after("Sun, 19 Oct 2025 03:27:40 GMT", now=now), 30.0, delta=0.01
        )
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=now), 0.0)

    def test_garbage_and_negative(self):
        self.assertIsNone(parse_retry_after("abc"))
        self.assertIsNone(parse_retry_after("-3"))
        self.assertIsNone(parse_retry_after(None))


class TestClientTimeoutCoupling(unittest.IsolatedAsyncioTestCase):
    def make(self, status=200, body=None, retry_after=None, **kw):
        self.seen_timeout = None

        def transport(url, headers, payload, timeout):
            self.seen_timeout = timeout
            return (status, body or ok_body(), retry_after)

        return OpenAICompatClient(api_key="k", model="m", transport=transport, **kw)

    async def test_default_timeout_used_when_no_budget(self):
        client = self.make(timeout=60.0)
        await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(self.seen_timeout, 60.0)

    async def test_remaining_wall_clock_wins(self):
        client = self.make(timeout=60.0)
        await client.complete([{"role": "user", "content": "hi"}], timeout=5.0)
        self.assertEqual(self.seen_timeout, 5.0)

    async def test_never_exceeds_default_even_if_budget_is_huge(self):
        client = self.make(timeout=30.0)
        await client.complete([{"role": "user", "content": "hi"}], timeout=600.0)
        self.assertEqual(self.seen_timeout, 30.0)

    async def test_retry_after_attached_to_error(self):
        client = self.make(status=429, body=b'{"error":{"message":"slow down"}}', retry_after="12")
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx.exception.retry_after_s, 12.0)

    async def test_two_tuple_transport_still_supported(self):
        def transport(url, headers, payload, timeout):
            return 429, b'{"error":{"message":"x"}}'

        client = OpenAICompatClient(api_key="k", model="m", transport=transport)
        with self.assertRaises(RetryableError) as ctx:
            await client.complete([{"role": "user", "content": "hi"}])
        self.assertIsNone(ctx.exception.retry_after_s)


class TestLLMAgentWallClock(unittest.IsolatedAsyncioTestCase):
    async def test_agent_passes_remaining_seconds(self):
        seen = {}

        def transport(url, headers, payload, timeout):
            seen["timeout"] = timeout
            return 200, ok_body()

        client = OpenAICompatClient(api_key="k", model="m", transport=transport, timeout=60.0)
        agent = LLMAgent(role="r", client=client, system_prompt="p")
        budget = Budget(BudgetLimits(tokens=5_000, seconds=30.0))
        await agent.run(Subtask(id="s", kind=SubtaskKind.RESEARCH, input="q"), budget)
        # 不能是 client 的固定 60s，应是这条链剩下的墙钟
        self.assertLess(seen["timeout"], 60.0)
        self.assertGreater(seen["timeout"], 0.0)

    async def test_exhausted_token_budget_blocks_call(self):
        called = {"n": 0}

        def transport(url, headers, payload, timeout):  # pragma: no cover - 不该被调用
            called["n"] += 1
            return 200, ok_body()

        client = OpenAICompatClient(api_key="k", model="m", transport=transport)
        agent = LLMAgent(role="r", client=client, system_prompt="p")
        budget = Budget(BudgetLimits(tokens=0, seconds=30.0))
        with self.assertRaises(BudgetExceeded):
            await agent.run(Subtask(id="s", kind=SubtaskKind.RESEARCH, input="q"), budget)
        self.assertEqual(called["n"], 0)


if __name__ == "__main__":
    unittest.main()
