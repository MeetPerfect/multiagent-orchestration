"""质量评分补充指标：Wilson 95% 置信区间与期望校准误差（ECE）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.quality import render_report, score, wilson_interval


def row(conf, label, shard: str = "s1") -> dict[str, str]:
    return {
        "finding_id": "f",
        "shard": shard,
        "key": "k",
        "value": "v",
        "confidence": conf,
        "label": label,
        "note": "",
    }


class TestWilsonInterval(unittest.TestCase):
    def test_zero_total_returns_none(self):
        self.assertIsNone(wilson_interval(0, 0))

    def test_known_value_for_half(self):
        lo, hi = wilson_interval(5, 10)
        self.assertAlmostEqual(lo, 0.2366, delta=0.001)
        self.assertAlmostEqual(hi, 0.7634, delta=0.001)

    def test_all_correct_upper_bound_is_one(self):
        lo, hi = wilson_interval(10, 10)
        self.assertLess(lo, 1.0)
        self.assertEqual(hi, 1.0)

    def test_all_wrong_lower_bound_is_zero(self):
        lo, hi = wilson_interval(0, 10)
        self.assertEqual(lo, 0.0)
        self.assertLess(hi, 0.5)

    def test_bounds_contain_point_estimate_and_clip(self):
        lo, hi = wilson_interval(3, 4)
        self.assertLessEqual(lo, 0.75)
        self.assertGreaterEqual(hi, 0.75)
        self.assertGreaterEqual(lo, 0.0)
        self.assertLessEqual(hi, 1.0)

    def test_invalid_correct_raises(self):
        with self.assertRaises(ValueError):
            wilson_interval(5, 3)
        with self.assertRaises(ValueError):
            wilson_interval(-1, 3)


class TestScoreCalibration(unittest.TestCase):
    def test_expected_calibration_error(self):
        # 90-100% 桶：2 条都对、均值置信度 0.95 → 误差 0.05，权重 2
        # 50-60% 桶：2 条都错、均值置信度 0.55 → 误差 0.55，权重 2
        # ECE = (2*0.05 + 2*0.55) / 4 = 0.3
        rows = [
            row("0.95", "correct"),
            row("0.95", "correct"),
            row("0.55", "wrong"),
            row("0.55", "wrong"),
        ]
        m = score(rows)
        self.assertAlmostEqual(m["ece"], 0.3)
        self.assertEqual(m["accuracy"], 0.5)

    def test_perfect_calibration_ece_zero(self):
        # 90-100% 桶内 2 对 1 错：均值 conf 0.9，acc≈0.667 → 用 conf=0.6667 精确对齐不现实；
        # 这里用两桶各 0 误差：conf 1.0 全对，conf 0.5 一桶（50-60%）1 对 1 错 → 均值 0.5, acc 0.5
        rows = [
            row("1.0", "correct"),
            row("1.0", "correct"),
            row("0.5", "correct"),
            row("0.5", "wrong"),
        ]
        m = score(rows)
        # 100% 桶 conf=1.0 acc=1.0 → 0；50-60% 桶 conf=0.5 acc=0.5 → 0
        self.assertEqual(m["ece"], 0.0)

    def test_unlabeled_rows_have_no_ci_or_ece(self):
        m = score([row("0.9", ""), row("0.9", "不确定")])
        self.assertIsNone(m["accuracy"])
        self.assertIsNone(m["accuracy_ci95"])
        self.assertIsNone(m["ece"])

    def test_invalid_confidence_excluded_from_ece(self):
        rows = [row("abc", "correct"), row("oops", "wrong")]
        m = score(rows)  # 两行都进 "?" 桶，不参与 ECE
        self.assertEqual(m["labeled"], 2)
        self.assertIsNone(m["ece"])
        self.assertIsNotNone(m["accuracy_ci95"])

    def test_missing_confidence_defaults_to_full_confidence(self):
        # 既有行为：confidence 缺省/空串按 1.0 处理（落在最高桶）
        m = score([row("", "wrong")])
        self.assertEqual(m["by_confidence"]["90-100%"]["labeled"], 1)
        self.assertEqual(m["ece"], 1.0)

    def test_accuracy_ci95_present_when_labeled(self):
        m = score([row("0.9", "correct")] * 4)
        self.assertEqual(m["accuracy"], 1.0)
        lo, hi = m["accuracy_ci95"]
        self.assertLess(lo, 1.0)
        self.assertEqual(hi, 1.0)

    def test_render_report_shows_ci_and_ece(self):
        text = render_report(score([row("0.95", "correct"), row("0.55", "wrong")]))
        self.assertIn("准确率 50%", text)
        self.assertIn("95% CI", text)
        self.assertIn("ECE", text)
        self.assertIn("90-100%", text)


if __name__ == "__main__":
    unittest.main()
