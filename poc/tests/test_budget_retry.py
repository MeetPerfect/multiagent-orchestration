"""预算与重试的单元测试。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.budget import Budget, BudgetLimits
from orchestra.errors import BudgetExceeded, FatalError, RetryableError
from orchestra.retry import RetryPolicy, backoff_schedule, call_with_retry


class TestBudget(unittest.TestCase):
    def test_token_budget(self):
        b = Budget(BudgetLimits(tokens=100, tool_calls=1, seconds=1))
        b.consume_tokens(100)
        with self.assertRaises(BudgetExceeded) as ctx:
            b.consume_tokens(1)
        self.assertEqual(ctx.exception.code, "BUDGET_TOKENS")

    def test_tool_call_budget(self):
        b = Budget(BudgetLimits(tokens=100, tool_calls=2, seconds=1))
        b.tool_call()
        b.tool_call()
        with self.assertRaises(BudgetExceeded) as ctx:
            b.tool_call()
        self.assertEqual(ctx.exception.code, "BUDGET_TOOL_CALLS")

    def test_wall_time_budget(self):
        fake_now = [0.0]
        b = Budget(BudgetLimits(seconds=1.0), clock=lambda: fake_now[0])
        fake_now[0] = 1.5
        with self.assertRaises(BudgetExceeded) as ctx:
            b.check_time()
        self.assertEqual(ctx.exception.code, "BUDGET_WALL_TIME")
        self.assertEqual(b.remaining_seconds(), 0.0)

    def test_negative_tokens_rejected(self):
        with self.assertRaises(ValueError):
            Budget().consume_tokens(-1)

    def test_snapshot_shape(self):
        snap = Budget().snapshot()
        self.assertEqual(
            set(snap),
            {
                "tokens_used",
                "tokens_limit",
                "tool_calls_used",
                "tool_calls_limit",
                "elapsed_s",
                "wall_limit_s",
            },
        )


class TestRetry(unittest.IsolatedAsyncioTestCase):
    async def test_backoff_schedule_matches_temporal_defaults(self):
        policy = RetryPolicy(max_attempts=4, initial_s=1.0, factor=2.0, cap_s=30.0)
        self.assertEqual(backoff_schedule(policy), [1.0, 2.0, 4.0])

    async def test_cap_applied(self):
        policy = RetryPolicy(max_attempts=5, initial_s=10.0, factor=2.0, cap_s=30.0)
        self.assertEqual(backoff_schedule(policy), [10.0, 20.0, 30.0, 30.0])

    async def test_retryable_exhausted(self):
        calls = []
        sleeps = []

        async def fn():
            calls.append(1)
            raise RetryableError("503")

        async def fake_sleep(s):
            sleeps.append(s)

        with self.assertRaises(RetryableError):
            await call_with_retry(
                fn,
                RetryPolicy(max_attempts=3, initial_s=1.0, jitter=False),
                sleep=fake_sleep,
            )
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    async def test_fatal_not_retried(self):
        calls = []

        async def fn():
            calls.append(1)
            raise FatalError("bad input")

        with self.assertRaises(FatalError):
            await call_with_retry(fn, RetryPolicy(max_attempts=5), sleep=_noop)
        self.assertEqual(len(calls), 1)

    async def test_non_orchestration_error_not_retried(self):
        calls = []

        async def fn():
            calls.append(1)
            raise ValueError("编程错误")

        with self.assertRaises(ValueError):
            await call_with_retry(fn, RetryPolicy(max_attempts=5), sleep=_noop)
        self.assertEqual(len(calls), 1)

    async def test_jitter_within_half_to_full(self):
        sleeps = []

        async def fn():
            raise RetryableError("503")

        async def fake_sleep(s):
            sleeps.append(s)

        with self.assertRaises(RetryableError):
            await call_with_retry(
                fn,
                RetryPolicy(max_attempts=2, initial_s=2.0, jitter=True),
                sleep=fake_sleep,
            )
        self.assertTrue(1.0 <= sleeps[0] <= 2.0, sleeps)


async def _noop(_: float) -> None:
    await asyncio.sleep(0)


if __name__ == "__main__":
    unittest.main()