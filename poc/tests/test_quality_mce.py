"""质量评分 MCE（最大校准误差）：最差桶的 |准确率 - 平均置信度| 与报告输出。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.quality import render_report, score


def _row(conf: str, label: str, shard: str = "s1") -> dict[str, str]:
    return {
        "finding_id": "f",
        "shard": shard,
        "key": "k",
        "value": "v",
        "confidence": conf,
        "label": label,
        "note": "",
    }


class TestQualityMce(unittest.TestCase):
    def test_perfect_calibration_is_zero(self):
        # 桶 90-100%：10 条置信度 0.9，9 对 1 错 → acc 0.9 == 平均置信度 0.9
        rows = [_row("0.9", "correct")] * 9 + [_row("0.9", "wrong")]
        m = score(rows)
        self.assertEqual(m["mce"], 0.0)
        self.assertEqual(m["ece"], 0.0)

    def test_worst_bucket_not_diluted(self):
        # 桶 90-100%：10 条，置信度 0.9，8 对 2 错 → acc 0.8，gap 0.1
        # 桶 50-60%：4 条，置信度 0.5，4 对 → acc 1.0，gap 0.5
        rows = [_row("0.9", "correct")] * 8 + [_row("0.9", "wrong")] * 2 + [_row("0.5", "correct")] * 4
        m = score(rows)
        self.assertAlmostEqual(m["mce"], 0.5, places=4)
        self.assertAlmostEqual(m["ece"], round((10 * 0.1 + 4 * 0.5) / 14, 4), places=4)
        self.assertGreater(m["mce"], m["ece"])

    def test_high_confidence_wrong_is_one(self):
        self.assertEqual(score([_row("1.0", "wrong")])["mce"], 1.0)

    def test_invalid_or_unlabeled_excluded(self):
        self.assertIsNone(score([_row("abc", "correct")])["mce"])
        self.assertIsNone(score([_row("0.9", "")])["mce"])
        self.assertIsNone(score([])["mce"])
        # 非法置信度行不污染合法桶
        rows = [_row("oops", "wrong"), _row("0.9", "correct")]
        self.assertEqual(score(rows)["mce"], 0.1)

    def test_confidence_clamped_to_unit(self):
        # 1.5 被夹到 1.0：桶 90-100%，acc 0，gap 1.0
        self.assertEqual(score([_row("1.5", "wrong")])["mce"], 1.0)

    def test_report_contains_mce_line(self):
        rows = [_row("0.9", "correct")] * 8 + [_row("0.9", "wrong")] * 2 + [_row("0.5", "correct")] * 4
        text = render_report(score(rows))
        self.assertIn("最大校准误差 MCE 50%", text)

    def test_report_omits_mce_when_none(self):
        rows = [_row("abc", "correct")]
        self.assertIsNone(score(rows)["mce"])
        text = render_report(score(rows))
        self.assertNotIn("MCE", text)


if __name__ == "__main__":
    unittest.main()
