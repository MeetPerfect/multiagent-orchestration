"""环境变量 → 账本配置：live_scan 与测试共用同一套口径。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.ledger import ledger_from_env


class TestLedgerFromEnv(unittest.TestCase):
    def test_unset_cap_disables_ledger(self):
        self.assertIsNone(ledger_from_env(":memory:", env={}))
        self.assertIsNone(ledger_from_env(":memory:", env={"ORCHESTRA_DAILY_TOKEN_CAP": "  "}))
        # ratio 设了但 cap 没设，仍然不启用
        self.assertIsNone(ledger_from_env(":memory:", env={"ORCHESTRA_RESERVE_RATIO": "0.5"}))

    def test_cap_only_defaults_ratio_zero(self):
        with tempfile.TemporaryDirectory() as td:
            ledger = ledger_from_env(str(Path(td) / "ledger.db"), env={"ORCHESTRA_DAILY_TOKEN_CAP": "1000"})
            self.assertIsNotNone(ledger)
            self.assertEqual(ledger.config.daily_tokens, 1000)
            self.assertEqual(ledger.config.reserve_ratio, 0.0)
            self.assertEqual(ledger.config.reserve_per_run, 0)
            ledger.close()

    def test_cap_and_ratio_drive_reservation(self):
        with tempfile.TemporaryDirectory() as td:
            env = {"ORCHESTRA_DAILY_TOKEN_CAP": "2000", "ORCHESTRA_RESERVE_RATIO": "0.25"}
            ledger = ledger_from_env(str(Path(td) / "ledger.db"), env=env)
            self.assertEqual(ledger.config.reserve_per_run, 500)
            r = ledger.reserve("t", ledger.config.reserve_per_run)
            self.assertEqual(ledger.reserved("t"), 500)
            r.release()
            ledger.close()

    def test_blank_ratio_is_zero(self):
        with tempfile.TemporaryDirectory() as td:
            env = {"ORCHESTRA_DAILY_TOKEN_CAP": "2000", "ORCHESTRA_RESERVE_RATIO": " "}
            ledger = ledger_from_env(str(Path(td) / "ledger.db"), env=env)
            self.assertEqual(ledger.config.reserve_ratio, 0.0)
            ledger.close()

    def test_invalid_values_raise(self):
        with self.assertRaises(ValueError):
            ledger_from_env(":memory:", env={"ORCHESTRA_DAILY_TOKEN_CAP": "abc"})
        with self.assertRaises(ValueError):
            ledger_from_env(
                ":memory:", env={"ORCHESTRA_DAILY_TOKEN_CAP": "1000", "ORCHESTRA_RESERVE_RATIO": "x"}
            )


if __name__ == "__main__":
    unittest.main()
