"""token 账本测试：日预算、按天隔离、跨重启持久化、与编排器联动。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import AgentOutput
from orchestra.budget import BudgetLimits
from orchestra.idempotency import NullResultStore
from orchestra.ledger import LedgerConfig, TokenLedger
from orchestra.models import Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.quota import QuotaExceeded
from orchestra.retry import RetryPolicy


class TestTokenLedger(unittest.TestCase):
    def make(self, daily: int = 1000) -> TokenLedger:
        return TokenLedger(":memory:", LedgerConfig(daily_tokens=daily))

    def test_charge_accumulates(self):
        ledger = self.make()
        self.assertEqual(ledger.charge("t1", 300), 300)
        self.assertEqual(ledger.charge("t1", 200), 500)
        self.assertEqual(ledger.remaining("t1"), 500)

    def test_tenants_are_isolated(self):
        ledger = self.make()
        ledger.charge("a", 900)
        self.assertEqual(ledger.used("b"), 0)
        ledger.check("b")  # 不受 a 影响

    def test_days_are_isolated(self):
        ledger = self.make()
        ledger.charge("a", 900, day="2026-12-11")
        self.assertEqual(ledger.used("a", day="2026-12-12"), 0)
        ledger.check("a", day="2026-12-12")

    def test_check_raises_when_exhausted(self):
        ledger = self.make(daily=100)
        ledger.charge("a", 100)
        with self.assertRaises(QuotaExceeded) as ctx:
            ledger.check("a")
        self.assertEqual(ctx.exception.code, "DAILY_TOKEN_CAP")

    def test_check_counts_estimate(self):
        ledger = self.make(daily=100)
        ledger.charge("a", 80)
        with self.assertRaises(QuotaExceeded):
            ledger.check("a", estimate=30)
        ledger.check("a", estimate=20)

    def test_charge_or_raise_marks_but_still_records(self):
        ledger = self.make(daily=100)
        with self.assertRaises(QuotaExceeded):
            ledger.charge_or_raise("a", 130)
        # 账要真实：超额部分照样记下来，否则下次又会"看起来有额度"
        self.assertEqual(ledger.used("a"), 130)

    def test_persists_across_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "ledger.db")
            first = TokenLedger(path, LedgerConfig(daily_tokens=1000))
            first.charge("a", 600)
            first.close()
            second = TokenLedger(path, LedgerConfig(daily_tokens=1000))
            self.assertEqual(second.used("a"), 600)
            second.close()

    def test_snapshot_shape(self):
        ledger = self.make(daily=500)
        ledger.charge("a", 200, day="2026-12-12")
        snap = ledger.snapshot("a", day="2026-12-12")
        self.assertEqual(snap["used"], 200)
        self.assertEqual(snap["remaining"], 300)
        self.assertEqual(snap["limit"], 500)

    def test_negative_tokens_rejected(self):
        with self.assertRaises(ValueError):
            self.make().charge("a", -1)


class CountingAgent:
    def __init__(self, tokens: int) -> None:
        self.tokens = tokens
        self.role = "worker"

    async def run(self, subtask, budget):  # type: ignore[no-untyped-def]
        budget.consume_tokens(self.tokens)
        return AgentOutput(text="done", tokens=self.tokens, tool_calls=0)


class TestOrchestratorLedger(unittest.TestCase):
    def build(self, ledger: TokenLedger, tokens: int) -> Orchestrator:
        return Orchestrator(
            agents={"worker": CountingAgent(tokens)},
            store=NullResultStore(),
            config=OrchestratorConfig(
                limits=BudgetLimits(tokens=100_000, seconds=10, tool_calls=0),
                retry=RetryPolicy(max_attempts=1, initial_s=0.0, jitter=False),
            ),
            ledger=ledger,
        )

    def subtasks(self, n: int = 2) -> list[Subtask]:
        return [
            Subtask(id=f"s{i}", kind=SubtaskKind.CODE_SCAN, input="x", role="worker")
            for i in range(n)
        ]

    def test_run_charges_actual_tokens(self):
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=10_000))
        asyncio.run(self.build(ledger, tokens=120).run("t", self.subtasks(3), tenant="a"))
        self.assertEqual(ledger.used("a"), 360)

    def test_run_rejected_once_cap_reached(self):
        # 入口检查只能保证"不超额启动"，跑到一半的花费仍可能把额度用穿，
        # 这是刻意的：账要真实，拦的是下一次 run
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=200))
        orch = self.build(ledger, tokens=150)
        asyncio.run(orch.run("t1", self.subtasks(1), tenant="a"))  # 150 < 200，放行
        asyncio.run(orch.run("t2", self.subtasks(1), tenant="a"))  # 300，超了但已跑完
        self.assertEqual(ledger.used("a"), 300)
        with self.assertRaises(QuotaExceeded):
            asyncio.run(orch.run("t3", self.subtasks(1), tenant="a"))

    def test_rejected_run_does_not_call_model(self):
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=0))
        agent = CountingAgent(100)
        orch = Orchestrator(
            agents={"worker": agent},
            store=NullResultStore(),
            config=OrchestratorConfig(
                limits=BudgetLimits(tokens=10_000, seconds=10, tool_calls=0),
                retry=RetryPolicy(max_attempts=1, initial_s=0.0, jitter=False),
            ),
            ledger=ledger,
        )
        with self.assertRaises(QuotaExceeded):
            asyncio.run(orch.run("t", self.subtasks(1), tenant="a"))
        self.assertEqual(ledger.used("a"), 0)


if __name__ == "__main__":
    unittest.main()