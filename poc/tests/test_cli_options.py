"""cli.py 新增选项：--reservation-lease-s 与 --prometheus。"""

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


class TestCliPrometheusAndLease(unittest.TestCase):
    def test_prometheus_flag_prints_metrics(self):
        r = run_cli("--runs", "1", "--prometheus")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("=== prometheus ===", r.stdout)
        self.assertIn("# TYPE orchestra_runs_total counter", r.stdout)
        self.assertIn("orchestra_runs_total 1", r.stdout)
        self.assertIn("orchestra_subtasks_total 4", r.stdout)
        self.assertIn("orchestra_tokens_total 1520", r.stdout)
        self.assertIn('orchestra_run_wall_ms{quantile="0.95"}', r.stdout)
        # Prometheus 段在 merge 与 trace 之前
        self.assertLess(r.stdout.index("=== prometheus ==="), r.stdout.index("=== merge ==="))

    def test_without_flag_no_metrics(self):
        r = run_cli("--runs", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("# TYPE orchestra_runs_total", r.stdout)
        self.assertNotIn("=== prometheus ===", r.stdout)

    def test_prometheus_with_zero_runs(self):
        r = run_cli("--runs", "0", "--prometheus")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("=== prometheus ===", r.stdout)
        self.assertIn("orchestra_runs_total 0", r.stdout)

    def test_reservation_lease_s_accepted(self):
        r = run_cli("--runs", "1", "--daily-tokens", "100000", "--reservation-lease-s", "60")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ledger: used=1520 reserved=0 limit=100000", r.stdout)

    def test_non_positive_lease_rejected_by_argparse(self):
        r = run_cli("--runs", "1", "--daily-tokens", "100000", "--reservation-lease-s", "0")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--reservation-lease-s 必须为正数", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


if __name__ == "__main__":
    unittest.main()
