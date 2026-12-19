"""租户日预算的预占-结算：堵住 check-then-charge 之间的 TOCTOU 洞。

没有预占时，两个并发 run 都会在入口读到"还有额度"然后都放行，
跑完记的账是两倍——额度不是被绕过，而是被同时读到的快照骗过去的。
"""

from __future__ import annotations

import asyncio
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.agents import FakeAgent
from orchestra.budget import BudgetLimits
from orchestra.idempotency import NullResultStore
from orchestra.ledger import LedgerConfig, TokenLedger
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig
from orchestra.quota import QuotaConfig, QuotaExceeded, QuotaManager


def today() -> str:
    return datetime.now(UTC).date().isoformat()


class TestReservation(unittest.TestCase):
    def make(self, daily: int = 1000) -> TokenLedger:
        return TokenLedger(":memory:", LedgerConfig(daily_tokens=daily, reserve_ratio=0.4))

    def test_reserve_holds_quota(self):
        ledger = self.make()
        r = ledger.reserve("a", 400)
        self.assertEqual(ledger.reserved("a"), 400)
        snap = ledger.snapshot("a")
        self.assertEqual(snap["reserved"], 400)
        self.assertEqual(snap["available"], 600)
        self.assertEqual(snap["used"], 0)
        self.assertEqual(r.amount, 400)

    def test_second_reserve_over_limit_raises(self):
        ledger = self.make(daily=1000)
        ledger.reserve("a", 600)
        with self.assertRaises(QuotaExceeded) as ctx:
            ledger.reserve("a", 500)  # 已预占 600，再来 500 → 1100 > 1000
        self.assertEqual(ctx.exception.code, "DAILY_TOKEN_CAP")

    def test_settle_releases_hold_and_charges_actual(self):
        ledger = self.make()
        r = ledger.reserve("a", 400)
        total = r.settle(120)
        self.assertEqual(total, 120)
        self.assertEqual(ledger.used("a"), 120)
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.snapshot("a")["available"], 880)

    def test_release_returns_hold_without_charge(self):
        ledger = self.make()
        r = ledger.reserve("a", 400)
        r.release()
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.used("a"), 0)

    def test_settle_and_release_are_idempotent(self):
        ledger = self.make()
        r = ledger.reserve("a", 400)
        r.settle(50)
        r.settle(50)  # 第二次 no-op，不能重复扣
        r.release()  # 已结算后 release 也是 no-op
        self.assertEqual(ledger.used("a"), 50)
        self.assertEqual(ledger.reserved("a"), 0)

    def test_release_twice_does_not_over_return(self):
        ledger = self.make()
        r1 = ledger.reserve("a", 400)
        r2 = ledger.reserve("a", 100)  # 已占 400，再占 100 → 共 500，未超
        self.assertEqual(ledger.reserved("a"), 500)
        r1.release()
        r1.release()
        self.assertEqual(ledger.reserved("a"), 100)  # 不能把 r2 的也退了
        r2.release()

    def test_reserve_zero_is_entry_check(self):
        ledger = self.make(daily=100)
        ledger.charge("a", 100)
        with self.assertRaises(QuotaExceeded):
            ledger.reserve("a", 0)
        ledger.charge("b", 99)
        ledger.reserve("b", 0)  # 未耗尽就放行，与旧 check 一致

    def test_reserve_negative_rejected(self):
        with self.assertRaises(ValueError):
            self.make().reserve("a", -1)

    def test_reserve_per_run_from_ratio(self):
        cfg = LedgerConfig(daily_tokens=1000, reserve_ratio=0.25)
        self.assertEqual(cfg.reserve_per_run, 250)
        self.assertEqual(LedgerConfig(daily_tokens=1000).reserve_per_run, 0)

    def test_old_db_without_reserved_column_migrates(self):
        """旧版 ledger.db 只有 tokens 列：升级后要能打开、能预占、旧数据不丢。"""
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "ledger.db")
            conn = sqlite3.connect(path)
            conn.execute(
                "CREATE TABLE token_ledger (tenant TEXT NOT NULL, day TEXT NOT NULL, "
                "tokens INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (tenant, day))"
            )
            conn.execute(
                "INSERT INTO token_ledger(tenant, day, tokens) VALUES ('a', ?, 500)", (today(),)
            )
            conn.commit()
            conn.close()

            ledger = TokenLedger(path, LedgerConfig(daily_tokens=1000))
            self.assertEqual(ledger.used("a"), 500)
            self.assertEqual(ledger.reserved("a"), 0)
            r = ledger.reserve("a", 200)
            self.assertEqual(ledger.reserved("a"), 200)
            r.settle(50)
            self.assertEqual(ledger.used("a"), 550)
            ledger.close()


class TestOrchestratorReservation(unittest.IsolatedAsyncioTestCase):
    def make_orch(self, ledger, agent=None, **cfg) -> Orchestrator:
        return Orchestrator(
            {"worker": agent or FakeAgent(tokens=100, latency_s=0.0)},
            NullResultStore(),
            OrchestratorConfig(limits=BudgetLimits(tokens=5_000, seconds=3.0)),
            ledger=ledger,
            **cfg,
        )

    def sub(self, sid: str = "s1") -> list[Subtask]:
        return [Subtask(id=sid, kind=SubtaskKind.RESEARCH, input="q")]

    async def test_single_run_settles_and_clears_hold(self):
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=1000, reserve_ratio=0.5))
        run = await self.make_orch(ledger).run("t1", self.sub(), tenant="a")
        self.assertEqual(run.status, Status.OK)
        self.assertEqual(ledger.used("a"), 100)
        self.assertEqual(ledger.reserved("a"), 0)

    async def test_concurrent_second_run_rejected_at_entry(self):
        # 每次预占 600，日上限 1000 → 第一个占住后，第二个在入口就该被拒，
        # 而不是两个都跑完再记账（那样就是 200 token 记成了两份的 400）
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=1000, reserve_ratio=0.6))
        slow = FakeAgent(tokens=100, latency_s=0.15)
        orch = self.make_orch(ledger, agent=slow)

        first = asyncio.create_task(orch.run("t1", self.sub("s1"), tenant="a"))
        await asyncio.sleep(0.02)  # 让第一个走到预占并进入 _run_inner
        self.assertEqual(ledger.reserved("a"), 600)

        with self.assertRaises(QuotaExceeded) as ctx:
            await orch.run("t2", self.sub("s2"), tenant="a")
        self.assertEqual(ctx.exception.code, "DAILY_TOKEN_CAP")

        await first
        self.assertEqual(ledger.used("a"), 100)
        self.assertEqual(ledger.reserved("a"), 0)

    async def test_quota_rejection_releases_reservation(self):
        # run 在 try 里抛异常（子任务数超配额）：预占必须退还，否则额度泄漏
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=1000, reserve_ratio=0.5))
        orch = self.make_orch(
            ledger, quota=QuotaManager(QuotaConfig(max_subtasks_per_task=1))
        )
        two = [
            Subtask(id="a", kind=SubtaskKind.RESEARCH, input="q1"),
            Subtask(id="b", kind=SubtaskKind.RESEARCH, input="q2"),
        ]
        with self.assertRaises(QuotaExceeded):
            await orch.run("t1", two, tenant="a")
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.used("a"), 0)

    async def test_rejected_reserve_rolls_back_cleanly(self):
        # 一次被拒（事务回滚）后连接必须还能继续用，且预占数不变
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=1000, reserve_ratio=0.95))
        orch = self.make_orch(ledger)
        run = await orch.run("t1", self.sub(), tenant="a")
        self.assertEqual(run.status, Status.OK)
        with self.assertRaises(QuotaExceeded):
            await orch.run("t2", self.sub(), tenant="a")
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.used("a"), 100)

    async def test_cancelled_run_releases_reservation(self):
        ledger = TokenLedger(":memory:", LedgerConfig(daily_tokens=1000, reserve_ratio=0.5))
        orch = self.make_orch(ledger, agent=FakeAgent(tokens=100, latency_s=5.0))
        task = asyncio.create_task(orch.run("t1", self.sub(), tenant="a"))
        await asyncio.sleep(0.02)
        self.assertEqual(ledger.reserved("a"), 500)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.used("a"), 0)


class TestCrossProcess(unittest.TestCase):
    def test_eight_processes_race_for_three_slots(self):
        """8 个进程共用同一个 ledger.db、各预占 300，日上限 1000 → 只能有 3 个成功。

        没有 BEGIN IMMEDIATE 时，多个进程可能都读到 pre-reserve 的 reserved=0，
        全部放行（reserved 记成 2400）。这里是跨进程互斥的回归测试。
        """
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "ledger.db")
            src = str(Path(__file__).resolve().parents[1] / "src")
            code = f"""
import sys
sys.path.insert(0, {src!r})
from orchestra.ledger import LedgerConfig, TokenLedger
from orchestra.quota import QuotaExceeded

ledger = TokenLedger({path!r}, LedgerConfig(daily_tokens=1000, reserve_ratio=0.3))
try:
    ledger.reserve("a", 300)
except QuotaExceeded as exc:
    print("DENIED", exc.code)
else:
    print("OK")
"""
            procs = [
                subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
                for _ in range(8)
            ]
            outs = [p.communicate(timeout=60)[0].strip() for p in procs]
            self.assertEqual(outs.count("OK"), 3, outs)
            self.assertEqual(outs.count("DENIED DAILY_TOKEN_CAP"), 5, outs)

            ledger = TokenLedger(path, LedgerConfig(daily_tokens=1000, reserve_ratio=0.3))
            self.assertEqual(ledger.reserved("a"), 900)
            self.assertEqual(ledger.used("a"), 0)
            ledger.close()

    def test_shared_file_reader_sees_settled_numbers(self):
        """两个 TokenLedger 实例（各自连接）共用同一文件，一边 settle 另一边能读到。"""
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "ledger.db")
            cfg = LedgerConfig(daily_tokens=1000, reserve_ratio=0.5)
            writer = TokenLedger(path, cfg)
            reader = TokenLedger(path, cfg)
            r = writer.reserve("a", 500)
            self.assertEqual(reader.reserved("a"), 500)
            self.assertEqual(reader.snapshot("a")["available"], 500)
            r.settle(80)
            self.assertEqual(reader.used("a"), 80)
            self.assertEqual(reader.reserved("a"), 0)
            writer.close()
            reader.close()


if __name__ == "__main__":
    unittest.main()