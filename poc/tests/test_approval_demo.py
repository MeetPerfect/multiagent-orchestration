"""approval_demo 冒烟：--auto 批准后退出码 0；没人批超时按拒绝退出码 1。"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "approval_demo.py"


def run_demo(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DEMO), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )


class TestApprovalDemo(unittest.TestCase):
    def test_auto_approve_exits_zero(self):
        r = run_demo("--auto", "--port", "0", "--timeout", "5")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("任务状态: ok", r.stdout)
        self.assertIn("approved=True", r.stdout)
        self.assertIn("operator=demo-bot", r.stdout)

    def test_nobody_approves_times_out_with_nonzero_exit(self):
        r = run_demo("--port", "0", "--timeout", "0.3")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("任务状态: failed", r.stdout)
        self.assertIn("APPROVAL_DENIED", r.stdout)


if __name__ == "__main__":
    unittest.main()
