"""cli.py 的账本选项：--daily-tokens / --reserve-ratio 能跑通，超限时优雅停止。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "orchestra.cli", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )


class TestCliLedger(unittest.TestCase):
    def test_ledger_snapshot_printed(self):
        r = run_cli("--runs", "1", "--daily-tokens", "100000", "--reserve-ratio", "0.1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("=== run 1 ===", r.stdout)
        self.assertIn("ledger: used=1520 reserved=0 limit=100000", r.stdout)
        self.assertIn("available=", r.stdout)

    def test_quota_exceeded_stops_gracefully(self):
        # 第一次 run 实耗 1520 > 日上限 1500；第二次入口在预占时就被拒，不该吐 traceback
        r = run_cli("--runs", "2", "--daily-tokens", "1500", "--reserve-ratio", "0.5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("=== run 1 ===", r.stdout)
        self.assertIn("=== run 2 被拒：日预算已耗尽（DAILY_TOKEN_CAP）===", r.stdout)
        self.assertNotIn("=== run 2 ===", r.stdout)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
