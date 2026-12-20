"""quality --score --json-out：把评分指标写成机器可读 JSON。"""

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

from orchestra.quality import SHEET_COLUMNS, load_sheet, main, score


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


class TestQualityJsonOut(unittest.TestCase):
    def test_score_json_out_creates_parents_and_matches_score(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, [_row("0.9", "correct"), _row("0.8", "wrong"), _row("0.5", "")])
            out = Path(td) / "nested" / "dir" / "metrics.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--score", str(sheet), "--json-out", str(out)])
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            data = json.loads(out.read_text(encoding="utf-8"))
            expected = json.loads(json.dumps(score(load_sheet(sheet)), ensure_ascii=False))
            self.assertEqual(data, expected)
            self.assertEqual(data["labeled"], 2)
            self.assertIn("ece", data)
            self.assertIn("mce", data)
            self.assertIn("brier", data)
            self.assertIn("准确率", buf.getvalue())

    def test_score_without_json_out_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, [_row("1.0", "correct")])
            before = set(Path(td).iterdir())
            with redirect_stdout(io.StringIO()):
                rc = main(["--score", str(sheet)])
            self.assertEqual(rc, 0)
            self.assertEqual(set(Path(td).iterdir()), before)

    def test_unlabeled_sheet_json_has_none_metrics(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, [_row("0.9", "")])
            out = Path(td) / "m.json"
            with redirect_stdout(io.StringIO()):
                rc = main(["--score", str(sheet), "--json-out", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["labeled"], 0)
            self.assertIsNone(data["accuracy"])
            self.assertIsNone(data["ece"])
            self.assertIsNone(data["brier"])
            self.assertIsNone(data["mce"])

    def test_json_out_without_score_errors(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            main(["--json-out", "/tmp/whatever.json"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("--json-out", err.getvalue())

    def test_json_out_overwrites_existing(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, [_row("0.9", "correct")])
            out = Path(td) / "m.json"
            out.write_text("stale", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                rc = main(["--score", str(sheet), "--json-out", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["accuracy"], 1.0)

    def test_json_is_utf8_and_trailing_newline(self):
        with tempfile.TemporaryDirectory() as td:
            sheet = Path(td) / "sheet.csv"
            _write_sheet(sheet, [_row("0.5", "wrong")])
            out = Path(td) / "m.json"
            with redirect_stdout(io.StringIO()):
                main(["--score", str(sheet), "--json-out", str(out)])
            raw = out.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            self.assertIn('"mce"', raw)


if __name__ == "__main__":
    unittest.main()
