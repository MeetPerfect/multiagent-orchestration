"""Prometheus 文本指标导出：格式合法、无需第三方依赖即可被抓取端解析。"""

from __future__ import annotations

import math
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.report import (
    Dashboard,
    _prom_escape_label,
    _prom_help,
    _prom_number,
    to_prometheus,
)

SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})? (\S+)$")


def parse(text: str) -> dict[str, dict[str, object]]:
    """极简解析器：返回 {metric: {"type": ..., "help": ..., "samples": {labels: value}}}"""
    out: dict[str, dict[str, object]] = {}
    for line in text.splitlines():
        if line.startswith("# HELP "):
            _, _, name, help_text = line.split(" ", 3)
            out.setdefault(name, {}).setdefault("samples", {})
            out[name]["help"] = help_text
        elif line.startswith("# TYPE "):
            _, _, name, kind = line.split(" ", 3)
            out.setdefault(name, {}).setdefault("samples", {})
            out[name]["type"] = kind
        else:
            m = SAMPLE.match(line)
            assert m, f"非法样本行: {line!r}"
            name, labels, value = m.group(1), m.group(2) or "", float(m.group(3))
            out.setdefault(name, {}).setdefault("samples", {})
            out[name]["samples"][labels] = value
    return out


class TestToPrometheus(unittest.TestCase):
    def test_empty_dashboard_valid_and_zero(self):
        text = to_prometheus(Dashboard())
        self.assertTrue(text.endswith("\n"))
        self.assertNotIn("\n\n", text)
        parsed = parse(text)
        self.assertEqual(parsed["orchestra_runs_total"]["samples"][""], 0.0)
        for name in ("orchestra_subtask_failure_rate", "orchestra_conflict_rate"):
            self.assertEqual(parsed[name]["samples"][""], 0.0)
        # 空样本时分位也是 0，不会缺行
        self.assertEqual(parsed["orchestra_run_wall_ms"]["samples"]['{quantile="0.5"}'], 0.0)

    def test_counters_and_rates(self):
        d = Dashboard(
            runs=2,
            subtasks=4,
            failed_subtasks=1,
            degraded_subtasks=1,
            degraded_runs=1,
            conflicts=2,
            unresolved_conflicts=1,
            total_tokens=600,
            wall_ms=[100.0, 300.0],
            subtask_ms=[100.0, 200.0, 300.0, 400.0],
        )
        p = parse(to_prometheus(d))
        def s(n: str) -> float:
            return p["orchestra_" + n]["samples"][""]
        self.assertEqual(s("runs_total"), 2)
        self.assertEqual(s("subtasks_total"), 4)
        self.assertEqual(s("subtasks_failed_total"), 1)
        self.assertEqual(s("subtasks_degraded_total"), 1)
        self.assertEqual(s("runs_degraded_total"), 1)
        self.assertEqual(s("conflicts_total"), 2)
        self.assertEqual(s("conflicts_unresolved_total"), 1)
        self.assertEqual(s("tokens_total"), 600)
        self.assertAlmostEqual(s("subtask_failure_rate"), 0.25)
        self.assertAlmostEqual(s("run_degrade_rate"), 0.5)
        self.assertAlmostEqual(s("conflict_rate"), 1.0)
        self.assertAlmostEqual(s("unresolved_conflict_rate"), 0.5)
        self.assertAlmostEqual(s("avg_tokens_per_run"), 300.0)
        wall = p["orchestra_run_wall_ms"]["samples"]
        self.assertEqual(wall['{quantile="0.5"}'], 100.0)
        self.assertEqual(wall['{quantile="0.95"}'], 300.0)
        self.assertEqual(wall['{quantile="1"}'], 300.0)
        el = p["orchestra_subtask_elapsed_ms"]["samples"]
        self.assertEqual(el['{quantile="0.5"}'], 200.0)
        self.assertEqual(el['{quantile="0.95"}'], 400.0)

    def test_every_metric_has_help_and_type(self):
        p = parse(to_prometheus(Dashboard(runs=1)))
        self.assertGreaterEqual(len(p), 15)
        for name, meta in p.items():
            self.assertIn("help", meta, name)
            self.assertIn("type", meta, name)
            self.assertIn(meta["type"], ("counter", "gauge"))
            self.assertTrue(meta["samples"], name)

    def test_counter_names_end_with_total(self):
        p = parse(to_prometheus(Dashboard()))
        counters = [n for n, m in p.items() if m["type"] == "counter"]
        self.assertTrue(counters)
        for name in counters:
            self.assertTrue(name.endswith("_total"), name)

    def test_custom_prefix(self):
        p = parse(to_prometheus(Dashboard(runs=1), prefix="estuary"))
        self.assertIn("estuary_runs_total", p)
        self.assertTrue(all(n.startswith("estuary_") for n in p))

    def test_invalid_prefix_rejected(self):
        for bad in ["", "1abc", "bad prefix", "a-b", "a\nb", "x y", "orchestra;drop"]:
            with self.assertRaises(ValueError):
                to_prometheus(Dashboard(), prefix=bad)

    def test_help_and_label_escaping(self):
        self.assertEqual(_prom_help("a\\b\nc"), "a\\\\b\\nc")
        self.assertEqual(_prom_escape_label('a"b\\c\nd'), 'a\\"b\\\\c\\nd')

    def test_number_formatting(self):
        self.assertEqual(_prom_number(3), "3")
        self.assertEqual(_prom_number(3.0), "3")
        self.assertEqual(_prom_number(0.25), "0.25")
        self.assertEqual(_prom_number(1 / 3), "0.333333")
        self.assertEqual(_prom_number(float("nan")), "NaN")
        self.assertEqual(_prom_number(float("inf")), "+Inf")
        self.assertEqual(_prom_number(float("-inf")), "-Inf")
        self.assertTrue(math.isnan(float(_prom_number(float("nan")))))

    def test_help_lines_never_contain_bare_newline(self):
        text = to_prometheus(Dashboard(runs=1))
        for line in text.splitlines():
            self.assertTrue(line.strip(), "不允许空行")
            if line.startswith("# HELP "):
                self.assertEqual(line.count("#"), 1)


if __name__ == "__main__":
    unittest.main()
