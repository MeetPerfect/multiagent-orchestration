"""replay --json-out：机器可读回放结果（ok / baseline_found / problems / variants）。"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

POC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(POC / "src"))

from orchestra import replay

FIXTURES = POC / "fixtures" / "regression.jsonl"
BASELINE = POC / "fixtures" / "baseline.json"


def _run(argv: list[str]) -> int:
    with mock.patch.object(sys, "argv", ["orchestra-replay", *argv]):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            return asyncio.run(replay.main())


class TestReplayJsonOut(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def test_ok_with_baseline_both_variants(self):
        out = self.dir / "nested" / "result.json"
        code = _run(
            [
                "--fixtures", str(FIXTURES),
                "--baseline", str(BASELINE),
                "--json-out", str(out),
            ]
        )
        self.assertEqual(code, 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["baseline_found"])
        self.assertEqual(data["problems"], [])
        self.assertEqual(set(data["variants"]), {"fanout", "single"})
        self.assertTrue(data["variants"]["fanout"]["cases"])

    def test_single_variant_only(self):
        out = self.dir / "single.json"
        code = _run(
            [
                "--fixtures", str(FIXTURES),
                "--baseline", str(BASELINE),
                "--variant", "fanout",
                "--json-out", str(out),
            ]
        )
        self.assertEqual(code, 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(set(data["variants"]), {"fanout"})

    def test_missing_baseline_marks_not_found(self):
        out = self.dir / "nobase.json"
        code = _run(
            [
                "--fixtures", str(FIXTURES),
                "--baseline", str(self.dir / "missing.json"),
                "--json-out", str(out),
            ]
        )
        self.assertEqual(code, 0)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertFalse(data["baseline_found"])
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])

    def test_regression_exit_1_and_problems_recorded(self):
        base = json.loads(BASELINE.read_text(encoding="utf-8"))
        base["total_tokens"] = 1  # 人为压低基线 → 必然报成本上涨
        bad_base = self.dir / "bad_base.json"
        bad_base.write_text(json.dumps(base, ensure_ascii=False), encoding="utf-8")
        out = self.dir / "regressed.json"
        code = _run(
            [
                "--fixtures", str(FIXTURES),
                "--baseline", str(bad_base),
                "--json-out", str(out),
            ]
        )
        self.assertEqual(code, 1)
        data = json.loads(out.read_text(encoding="utf-8"))
        self.assertFalse(data["ok"])
        self.assertTrue(data["baseline_found"])
        self.assertTrue(any("token" in p for p in data["problems"]))

    def test_update_baseline_also_writes_json(self):
        base_out = self.dir / "new_base.json"
        json_out = self.dir / "with_update.json"
        code = _run(
            [
                "--fixtures", str(FIXTURES),
                "--baseline", str(base_out),
                "--update-baseline",
                "--json-out", str(json_out),
            ]
        )
        self.assertEqual(code, 0)
        data = json.loads(json_out.read_text(encoding="utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(base_out.exists())


if __name__ == "__main__":
    unittest.main()