"""渲染层安全测试：模型输出是不可信数据，不能原样进 HTML / CSV。"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from orchestra.render_html import neutralize_formula, render_csv, render_html

XSS = "<script>alert('x')</script>"
FORMULA = '=HYPERLINK("http://evil.example","点我")'


def report_with(*values: str) -> dict:
    return {
        "task_id": "t",
        "repo": "demo",
        "facts": {f"issue:/a/b.go:{i + 1}": v for i, v in enumerate(values)},
        "conflicts": [],
        "unresolved": [],
        "sections": [{"subtask_id": "s1", "status": "ok", "summary": XSS}],
        "fanout": {"results": [{"subtask_id": "s1", "status": "ok", "tokens": 10, "elapsed_ms": 20}]},
    }


class TestHtmlEscaping(unittest.TestCase):
    def test_script_tag_is_escaped(self):
        out = render_html(report_with(XSS))
        self.assertNotIn("<script>alert", out)
        self.assertIn("&lt;script&gt;", out)

    def test_script_tag_in_repo_name_is_escaped(self):
        report = report_with("边界缺失: 空指针")
        report["repo"] = "<img src=x onerror=alert(1)>"
        out = render_html(report)
        self.assertNotIn("<img src=x", out)
        self.assertIn("&lt;img", out)

    def test_quotes_escaped_in_attributes_are_not_a_bug(self):
        out = render_html(report_with('边界缺失: 引号 " 和 \' 都要转义'))
        self.assertIn("&quot;", out)

    def test_tag_column_extracts_type_not_raw_colon(self):
        out = render_html(report_with("并发竞争: 注册查重非原子"))
        self.assertIn("并发竞争", out)
        self.assertIn("注册查重非原子", out)

    def test_empty_report_still_renders(self):
        out = render_html({"task_id": "t", "facts": {}, "conflicts": [], "sections": []})
        self.assertIn("无发现", out)


class TestCsvInjection(unittest.TestCase):
    def test_formula_prefix_is_neutralized(self):
        self.assertEqual(neutralize_formula("=1+1"), "'=1+1")
        self.assertEqual(neutralize_formula("+1"), "'+1")
        self.assertEqual(neutralize_formula("-1"), "'-1")
        self.assertEqual(neutralize_formula("@cmd"), "'@cmd")
        self.assertEqual(neutralize_formula("正常文本"), "正常文本")

    def test_csv_rows_neutralize_formula_values(self):
        out = render_csv(report_with(FORMULA))
        self.assertNotIn(',=HYPERLINK', out)
        self.assertIn("\"'=HYPERLINK", out)

    def test_csv_keeps_line_numbers_numeric(self):
        out = render_csv(report_with("边界缺失: x"))
        self.assertIn(",1,", out)

    def test_plain_text_untouched(self):
        out = render_csv(report_with("边界缺失: 未校验参数"))
        self.assertIn("边界缺失: 未校验参数", out)
        self.assertNotIn("'边界缺失", out)


class TestNoRawInterpolation(unittest.TestCase):
    def test_no_fstring_splice_of_untrusted_values(self):
        # 结构守门：渲染层不允许出现 "{" + 可疑变量 + "}" 的直接拼接（只允许走 _esc）
        src = (Path(__file__).resolve().parents[1] / "src" / "orchestra" / "render_html.py").read_text()
        raw = re.findall(r"\{(?!_esc\(|card_html|facts_table|shard_table|CSS)[a-z_]*value[a-z_]*\}", src)
        self.assertEqual(raw, [], f"发现未转义的拼接: {raw}")


if __name__ == "__main__":
    unittest.main()