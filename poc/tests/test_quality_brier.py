"""质量评分 Brier 分数：mean((置信度 - 实际对错)^2)，非法/缺失置信度的处理与报告输出。"""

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


class TestQualityBrier(unittest.TestCase):
    def test_perfect_predictions_zero(self):
        rows = [_row("1.0", "correct"), _row("0.0", "wrong")]
        self.assertEqual(score(rows)["brier"], 0.0)

    def test_high_confidence_wrong_is_one(self):
        self.assertEqual(score([_row("1.0", "wrong")])["brier"], 1.0)

    def test_mixed_hand_computed(self):
        # (0.9-1)^2=0.01, (0.8-0)^2=0.64, (0.8-1)^2=0.04 -> 0.69/3 = 0.23
        rows = [_row("0.9", "correct"), _row("0.8", "wrong"), _row("0.8", "correct")]
        self.assertAlmostEqual(score(rows)["brier"], 0.23, places=4)

    def test_unlabeled_rows_ignored(self):
        rows = [_row("0.5", ""), _row("0.5", "maybe"), _row("0.5", "correct")]
        self.assertAlmostEqual(score(rows)["brier"], 0.25, places=4)

    def test_invalid_confidence_excluded(self):
        rows = [_row("not-a-number", "wrong"), _row("0.5", "correct")]
        self.assertAlmostEqual(score(rows)["brier"], 0.25, places=4)

    def test_all_invalid_or_unlabeled_is_none(self):
        self.assertIsNone(score([_row("abc", "correct")])["brier"])
        self.assertIsNone(score([_row("0.9", "")])["brier"])
        self.assertIsNone(score([])["brier"])

    def test_report_contains_brier_line(self):
        text = render_report(score([_row("0.9", "correct"), _row("0.8", "wrong")]))
        # (0.01+0.64)/2 = 0.325 -> 0.325
        self.assertIn("Brier 分数 0.325", text)

    def test_report_omits_brier_when_none(self):
        rows = [_row("abc", "correct")]
        self.assertIsNone(score(rows)["brier"])
        text = render_report(score(rows))
        self.assertNotIn("Brier", text)


if __name__ == "__main__":
    unittest.main()