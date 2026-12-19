"""findings 质量抽检：确定性抽样、标注表往返、准确率与置信度校准。

口径：准确率 = 抽检样本中被标 correct 的比例（precision 的抽样估计），
空 label 不计入分母——未标注不是"错"，更不是"对"。
"""

from __future__ import annotations

import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchestra.quality import (
    Finding,
    export_label_sheet,
    load_recordings,
    load_report,
    load_sheet,
    main,
    parse_label,
    render_report,
    sample,
    score,
)


def make(n: int = 10) -> list[Finding]:
    return [
        Finding(
            finding_id=f"s#{i}",
            shard="s1",
            key=f"issue:f{i}.go:{i + 1}",
            value=f"问题 {i}",
            confidence=0.5 + 0.05 * i,
        )
        for i in range(n)
    ]


class TestRecordings(unittest.TestCase):
    def test_load_real_recordings(self):
        findings = load_recordings(ROOT / "fixtures" / "live-recordings")
        self.assertEqual(len(findings), 10)
        self.assertEqual({f.shard for f in findings}, {"shard-1", "shard-2", "shard-3"})
        self.assertTrue(all(f.key and f.value for f in findings))
        self.assertTrue(all(0.0 <= f.confidence <= 1.0 for f in findings))

    def test_finding_ids_unique(self):
        findings = load_recordings(ROOT / "fixtures" / "live-recordings")
        ids = [f.finding_id for f in findings]
        self.assertEqual(len(ids), len(set(ids)))


class TestSampling(unittest.TestCase):
    def test_same_seed_same_sample(self):
        fs = make(30)
        a = [f.finding_id for f in sample(fs, 8, seed=42)]
        b = [f.finding_id for f in sample(list(reversed(fs)), 8, seed=42)]
        # 输入顺序打乱也必须抽到同一批：抽检要可复现
        self.assertEqual(a, b)

    def test_different_seed_changes_sample(self):
        fs = make(30)
        a = {f.finding_id for f in sample(fs, 8, seed=0)}
        b = {f.finding_id for f in sample(fs, 8, seed=1)}
        self.assertNotEqual(a, b)

    def test_n_larger_than_population_returns_all(self):
        fs = make(5)
        self.assertEqual(len(sample(fs, 20, seed=0)), 5)

    def test_sample_is_subset_without_duplicates(self):
        fs = make(20)
        picked = sample(fs, 7, seed=3)
        self.assertEqual(len(picked), 7)
        self.assertTrue({f.finding_id for f in picked} <= {f.finding_id for f in fs})


class TestSheetRoundTrip(unittest.TestCase):
    def test_export_columns_and_blank_labels(self):
        with tempfile.TemporaryDirectory() as td:
            path = export_label_sheet(make(3), Path(td) / "sheet.csv")
            with path.open(encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
        self.assertEqual(len(rows), 3)
        self.assertEqual(
            list(rows[0].keys()), ["finding_id", "shard", "key", "value", "confidence", "label", "note"]
        )
        self.assertTrue(all(r["label"] == "" for r in rows))
        self.assertEqual(rows[0]["confidence"], "0.50")

    def test_unlabeled_sheet_has_no_accuracy(self):
        with tempfile.TemporaryDirectory() as td:
            path = export_label_sheet(make(4), Path(td) / "sheet.csv")
            rows = load_sheet(path)
        m = score(rows)
        self.assertEqual(m["labeled"], 0)
        self.assertIsNone(m["accuracy"])
        self.assertIn("还没有可计算的准确率", render_report(m))

    def test_labeled_sheet_round_trip(self):
        """导出 → 填 label → 读回 → 算准确率，走一遍真实流程。"""
        with tempfile.TemporaryDirectory() as td:
            path = export_label_sheet(make(4), Path(td) / "sheet.csv")
            rows = load_sheet(path)
            labels = ["correct", "wrong", "correct", ""]
            for r, lab in zip(rows, labels, strict=True):
                r["label"] = lab
            with path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)
            m = score(load_sheet(path))
        self.assertEqual(m["labeled"], 3)  # 空 label 不计入分母
        self.assertEqual(m["unlabeled"], 1)
        self.assertEqual(m["correct"], 2)
        self.assertAlmostEqual(m["accuracy"], 2 / 3)


class TestScore(unittest.TestCase):
    def rows(self) -> list[dict[str, str]]:
        return [
            {"finding_id": "a", "shard": "s1", "confidence": "0.95", "label": "correct"},
            {"finding_id": "b", "shard": "s1", "confidence": "0.92", "label": "correct"},
            {"finding_id": "c", "shard": "s2", "confidence": "0.96", "label": "wrong"},
            {"finding_id": "d", "shard": "s2", "confidence": "0.55", "label": "wrong"},
            {"finding_id": "e", "shard": "s2", "confidence": "0.50", "label": ""},
        ]

    def test_overall_accuracy(self):
        m = score(self.rows())
        self.assertEqual(m["labeled"], 4)
        self.assertEqual(m["correct"], 2)
        self.assertAlmostEqual(m["accuracy"], 0.5)

    def test_confidence_calibration_buckets(self):
        m = score(self.rows())
        self.assertEqual(m["by_confidence"]["90-100%"]["labeled"], 3)
        self.assertEqual(m["by_confidence"]["90-100%"]["correct"], 2)
        self.assertAlmostEqual(m["by_confidence"]["90-100%"]["accuracy"], round(2 / 3, 4))
        self.assertEqual(m["by_confidence"]["50-60%"]["labeled"], 1)
        self.assertEqual(m["by_confidence"]["50-60%"]["accuracy"], 0.0)

    def test_by_shard(self):
        m = score(self.rows())
        self.assertEqual(m["by_shard"]["s1"]["labeled"], 2)
        self.assertEqual(m["by_shard"]["s1"]["accuracy"], 1.0)
        self.assertEqual(m["by_shard"]["s2"]["labeled"], 2)
        self.assertEqual(m["by_shard"]["s2"]["accuracy"], 0.0)

    def test_parse_label_variants(self):
        for t in ("correct", "TRUE", "1", "yes", "对"):
            self.assertIs(parse_label(t), True)
        for f in ("wrong", "FALSE", "0", "no", "错"):
            self.assertIs(parse_label(f), False)
        for u in ("", None, "不确定", "maybe"):
            self.assertIsNone(parse_label(u))

    def test_report_mentions_accuracy(self):
        text = render_report(score(self.rows()))
        self.assertIn("准确率 50%", text)
        self.assertIn("90-100%", text)


class TestLoadReport(unittest.TestCase):
    def _write_report(self, td: str) -> Path:
        report = {
            "repo": "/tmp/repo",
            "shards": 2,
            "fanout": {
                "results": [
                    {
                        "subtask_id": "shard-1",
                        "findings": [
                            {"key": "issue:a.go:1", "value": "问题 A", "confidence": 0.9},
                            {"key": "", "value": "缺 key 跳过"},
                            "not-a-dict",
                        ],
                    },
                    {
                        "subtask_id": "shard-2",
                        "findings": [{"key": "issue:b.go:2", "value": "问题 B"}],
                    },
                    {"subtask_id": "shard-3"},
                    "garbage",
                ]
            },
        }
        path = Path(td) / "live-scan.json"
        path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return path

    def test_load_report_extracts_shard_findings(self):
        with tempfile.TemporaryDirectory() as td:
            findings = load_report(self._write_report(td))
        self.assertEqual(len(findings), 2)
        self.assertEqual([f.finding_id for f in findings], ["shard-1#0", "shard-2#0"])
        self.assertEqual([f.shard for f in findings], ["shard-1", "shard-2"])
        self.assertEqual(findings[0].confidence, 0.9)
        self.assertEqual(findings[1].confidence, 1.0)  # 缺 confidence 默认 1.0

    def test_report_findings_feed_sample_and_export(self):
        with tempfile.TemporaryDirectory() as td:
            report = self._write_report(td)
            out = Path(td) / "sheet.csv"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["--report", str(report), "--n", "1", "--seed", "0", "--export", str(out)])
            self.assertEqual(rc, 0)
            rows = load_sheet(out)
        self.assertEqual(len(rows), 1)
        self.assertIn("共 2 条 findings，抽 1 条", buf.getvalue())
        self.assertEqual(rows[0]["label"], "")

    def test_main_with_recordings_still_default(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td, redirect_stdout(buf):
            rc = main(["--export", str(Path(td) / "s.csv"), "--n", "3"])
        self.assertEqual(rc, 0)
        self.assertIn("共 10 条 findings", buf.getvalue())


if __name__ == "__main__":
    unittest.main()