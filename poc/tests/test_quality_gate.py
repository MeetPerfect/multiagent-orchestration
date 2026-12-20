"""quality --score 校准门禁：--max-ece / --max-mce 超限退出码 1。"""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.quality import SHEET_COLUMNS, main


def _write_sheet(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SHEET_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow(r)


def _row(conf: str, label: str) -> dict[str, str]:
    return {
        "finding_id": "f1",
        "shard": "s1",
        "key": "k",
        "value": "v",
        "confidence": conf,
        "label": label,
        "note": "",
    }


# 置信度 1.0 全答错：ECE=1.0，MCE=1.0（最差情况）
BAD_ROWS = [_row("1.0", "wrong")]
# 9 对 1 错、置信度 0.9：ECE=0.0，MCE=0.0（完美校准）
GOOD_ROWS = [_row("0.9", "correct")] * 9 + [_row("0.9", "wrong")]


class TestQualityGate(unittest.TestCase):
    def _run(self, rows, argv):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, rows)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = main(["--score", str(sheet), *argv])
            return rc, out.getvalue(), err.getvalue(), td

    def test_good_sheet_passes_strict_limits(self):
        rc, _, err, _ = self._run(GOOD_ROWS, ["--max-ece", "0.0", "--max-mce", "0.0"])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")

    def test_ece_exceeded_returns_one(self):
        rc, _, err, _ = self._run(BAD_ROWS, ["--max-ece", "0.2"])
        self.assertEqual(rc, 1)
        self.assertIn("校准门禁未通过", err)
        self.assertIn("ECE 1.0000 > 0.2", err)

    def test_mce_exceeded_returns_one(self):
        rc, _, err, _ = self._run(BAD_ROWS, ["--max-mce", "0.5"])
        self.assertEqual(rc, 1)
        self.assertIn("MCE 1.0000 > 0.5", err)

    def test_mce_can_fail_while_ece_passes(self):
        # 造一个 ECE 低但 MCE 高的样本：大桶几乎完美，小桶全错
        rows = [_row("0.9", "correct")] * 18 + [_row("0.9", "wrong")] * 2 + [_row("0.1", "correct")] * 1
        # 桶 90-100%: acc 0.9 == conf 0.9 → gap 0；桶 10-20%: acc 1.0, conf 0.1 → gap 0.9
        # ECE = 20*0 + 1*0.9 / 21 ≈ 0.043；MCE = 0.9
        rc, _, err, _ = self._run(rows, ["--max-ece", "0.1", "--max-mce", "0.5"])
        self.assertEqual(rc, 1)
        self.assertIn("MCE", err)
        self.assertNotIn("ECE", err)

    def test_none_metrics_do_not_fail_gate(self):
        # 未标注 → accuracy/ece/mce 均 None，门禁不触发
        rc, _, err, _ = self._run([_row("0.9", "")], ["--max-ece", "0.0", "--max-mce", "0.0"])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")

    def test_json_out_still_written_when_gate_fails(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            out_json = Path(td) / "m.json"
            _write_sheet(sheet, BAD_ROWS)
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                rc = main(["--score", str(sheet), "--json-out", str(out_json), "--max-ece", "0.2"])
            self.assertEqual(rc, 1)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(data["ece"], 1.0)

    def test_gate_without_score_errors(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            main(["--max-ece", "0.2"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--score", err.getvalue())

    def test_out_of_range_limit_errors(self):
        for argv in (["--max-ece", "1.5"], ["--max-ece", "-0.1"], ["--max-mce", "2"]):
            with self.subTest(argv=argv), tempfile.TemporaryDirectory() as td:
                sheet = Path(td) / "sheet.csv"
                _write_sheet(sheet, GOOD_ROWS)
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    main(["--score", str(sheet), *argv])
                self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
