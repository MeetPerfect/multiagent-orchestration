"""预占租约：进程被 kill -9 没来得及结算的预占，过期后能被回收，不会永久占额度。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.ledger import LedgerConfig, TokenLedger, ledger_from_env
from orchestra.quota import QuotaExceeded


class TestReservationLease(unittest.TestCase):
    def make(self, daily: int = 1000, lease: float = 60.0) -> TokenLedger:
        ledger = TokenLedger(
            ":memory:",
            LedgerConfig(daily_tokens=daily, reserve_ratio=0.5, reservation_lease_s=lease),
        )
        self.addCleanup(ledger.close)
        return ledger

    def test_expired_reservation_reclaimed(self):
        ledger = self.make()
        r = ledger.reserve("a", 500)
        self.assertEqual(ledger.reserved("a"), 500)
        self.assertIsNotNone(r.expires_at)
        self.assertEqual(ledger.reclaim_expired(now=r.expires_at + 1), 1)
        self.assertEqual(ledger.reserved("a"), 0)

    def test_unexpired_not_reclaimed(self):
        ledger = self.make()
        r = ledger.reserve("a", 500)
        self.assertEqual(ledger.reclaim_expired(now=r.expires_at - 1), 0)
        self.assertEqual(ledger.reserved("a"), 500)

    def test_reserve_auto_reclaims_expired(self):
        ledger = self.make(daily=1000)
        ledger.reserve("a", 600, now=1000.0)
        # 租约未到期：再预占 500 超限
        with self.assertRaises(QuotaExceeded):
            ledger.reserve("a", 500, now=1001.0)
        # 租约到期：reserve 事务内自动回收旧的 600，再预占 600 成功
        r2 = ledger.reserve("a", 600, now=1000.0 + 61.0)
        self.assertEqual(ledger.reserved("a"), 600)
        self.assertTrue(r2.reservation_id)

    def test_settle_after_reclaim_does_not_double_reduce(self):
        ledger = self.make()
        r = ledger.reserve("a", 500)
        ledger.reclaim_expired(now=r.expires_at + 1)
        r.settle(80)
        self.assertEqual(ledger.used("a"), 80)
        self.assertEqual(ledger.reserved("a"), 0)

    def test_release_after_reclaim_cannot_touch_others(self):
        ledger = self.make()
        r1 = ledger.reserve("a", 300)
        ledger.reclaim_expired(now=r1.expires_at + 1)
        r2 = ledger.reserve("a", 300)
        r1.release()  # r1 已被回收，release 不得再减 reserved
        self.assertEqual(ledger.reserved("a"), 300)
        r2.release()
        self.assertEqual(ledger.reserved("a"), 0)

    def test_settle_removes_reservation_row(self):
        ledger = self.make()
        r = ledger.reserve("a", 500)
        r.settle(100)
        self.assertEqual(ledger.reclaim_expired(now=r.expires_at + 1), 0)
        self.assertEqual(ledger.used("a"), 100)
        self.assertEqual(ledger.reserved("a"), 0)

    def test_zero_amount_creates_no_reservation(self):
        ledger = self.make()
        r = ledger.reserve("a", 0)
        self.assertIsNone(r.reservation_id)
        self.assertEqual(ledger.reclaim_expired(now=1e12), 0)

    def test_partial_expire_only_reclaims_expired_ones(self):
        ledger = self.make(daily=1000, lease=10)
        ledger.reserve("a", 300, now=100.0)  # expires 110
        ledger.reserve("a", 300, now=105.0)  # expires 115
        self.assertEqual(ledger.reclaim_expired(now=112.0), 1)
        self.assertEqual(ledger.reserved("a"), 300)

    def test_reclaim_spans_tenants_and_days(self):
        ledger = self.make(daily=1000, lease=10)
        ledger.reserve("a", 200, now=100.0)
        ledger.reserve("b", 300, now=100.0)
        self.assertEqual(ledger.reclaim_expired(now=200.0), 2)
        self.assertEqual(ledger.reserved("a"), 0)
        self.assertEqual(ledger.reserved("b"), 0)

    def test_lease_must_be_positive(self):
        with self.assertRaises(ValueError):
            LedgerConfig(reservation_lease_s=0)
        with self.assertRaises(ValueError):
            LedgerConfig(reservation_lease_s=-1)

    def test_env_lease_setting(self):
        ledger = ledger_from_env(
            ":memory:",
            env={"ORCHESTRA_DAILY_TOKEN_CAP": "1000", "ORCHESTRA_RESERVATION_LEASE_S": "120"},
        )
        self.assertIsNotNone(ledger)
        self.assertEqual(ledger.config.reservation_lease_s, 120.0)


if __name__ == "__main__":
    unittest.main()
