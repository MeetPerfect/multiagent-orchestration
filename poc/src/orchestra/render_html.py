"""把扫描结果渲染成可交付的 HTML / CSV，并处理"模型输出进下游 sink"的注入问题。

模型输出是不可信数据：它可能包含 `<script>`，也可能以 `=`、`+`、`-`、`@` 开头，
在 Excel 里会被当公式执行（CSV 注入）。这两类都是"看起来只是文本"的实际风险。

规则：
- HTML：所有来自模型/仓库路径的文本一律 `html.escape`，不拼接、不信任
- CSV：首字符命中 `= + - @ \\t \\r` 时前置单引号，让表格软件当纯文本
- 不做 markdown 直出（markdown 也能注入 HTML），要好看的排版就生成这份 HTML
"""

from __future__ import annotations

import csv
import html
import io
from collections.abc import Iterable
from typing import Any

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

CSS = """
:root { --fg:#1f2328; --muted:#6b7280; --line:#e5e7eb; --accent:#2563eb; --bg:#ffffff; }
* { box-sizing: border-box; }
body { margin:0; padding:32px; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
       color:var(--fg); background:#f6f7f9; line-height:1.6; }
.wrap { max-width:1080px; margin:0 auto; }
h1 { font-size:22px; margin:0 0 4px; }
.meta { color:var(--muted); font-size:13px; margin-bottom:24px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; margin-bottom:24px; }
.card { background:var(--bg); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
.card .k { font-size:12px; color:var(--muted); }
.card .v { font-size:22px; font-weight:600; margin-top:2px; }
section { background:var(--bg); border:1px solid var(--line); border-radius:10px; padding:20px; margin-bottom:20px; }
h2 { font-size:15px; margin:0 0 14px; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th { text-align:left; font-weight:600; color:var(--muted); border-bottom:1px solid var(--line); padding:8px 10px; font-size:12px; }
td { border-bottom:1px solid #f1f2f4; padding:10px; vertical-align:top; }
tr:last-child td { border-bottom:none; }
code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; background:#f3f4f6; padding:1px 5px; border-radius:4px; word-break:break-all; }
.tag { display:inline-block; font-size:11px; padding:1px 7px; border-radius:99px; background:#eef2ff; color:#3730a3; }
.empty { color:var(--muted); font-size:13px; }
"""


def neutralize_formula(value: str) -> str:
    """防 CSV 公式注入：Excel/Sheets 会把 = + - @ 开头的单元格当公式求值。"""
    if value and value[0] in FORMULA_PREFIXES:
        return "'" + value
    return value


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _split_key(key: str) -> tuple[str, str]:
    """issue:<file>:<line> → (file, line)；解析不了就整串当位置。"""
    parts = key.split(":")
    if len(parts) >= 3 and parts[-1].isdigit():
        return ":".join(parts[1:-1]), parts[-1]
    return key, ""


def render_html(
    report: dict[str, Any],
    *,
    title: str = "分片排查报告",
    extra_summary: dict[str, Any] | None = None,
) -> str:
    facts = report.get("facts") or {}
    conflicts = report.get("conflicts") or []
    unresolved = report.get("unresolved") or []
    sections = report.get("sections") or []
    repo = report.get("repo") or report.get("task_id") or ""

    ok_count = sum(1 for s in sections if s.get("status") == "ok")
    cards = [
        ("目标", repo or "-"),
        ("分片", str(len(sections))),
        ("成功分片", f"{ok_count}/{len(sections)}"),
        ("发现", str(len(facts))),
        ("冲突", f"{len(unresolved)}/{len(conflicts)}"),
    ]
    for k, v in (extra_summary or {}).items():
        cards.append((k, v))

    rows = []
    for key in sorted(facts):
        file, line = _split_key(key)
        value = facts[key]
        tag = value.split(":")[0] if ":" in value else "—"
        desc = value.split(":", 1)[1].strip() if ":" in value else value
        rows.append(
            "<tr>"
            f"<td><span class='tag'>{_esc(tag)}</span></td>"
            f"<td><code>{_esc(file)}</code></td>"
            f"<td>{_esc(line)}</td>"
            f"<td>{_esc(desc)}</td>"
            "</tr>"
        )

    shard_rows = []
    for r in report.get("fanout", {}).get("results", []) or []:
        shard_rows.append(
            "<tr>"
            f"<td>{_esc(r.get('subtask_id'))}</td>"
            f"<td>{_esc(r.get('status'))}</td>"
            f"<td>{_esc(r.get('tokens'))}</td>"
            f"<td>{_esc(r.get('elapsed_ms'))}</td>"
            f"<td>{_esc(len(r.get('findings') or []))}</td>"
            "</tr>"
        )

    facts_table = (
        "<table><thead><tr><th>类型</th><th>文件</th><th>行</th><th>描述</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        if rows
        else "<p class='empty'>无发现</p>"
    )
    shard_table = (
        "<table><thead><tr><th>分片</th><th>状态</th><th>token</th><th>耗时(ms)</th><th>finding</th></tr></thead>"
        f"<tbody>{''.join(shard_rows)}</tbody></table>"
        if shard_rows
        else "<p class='empty'>无分片数据</p>"
    )
    card_html = "".join(
        f"<div class='card'><div class='k'>{_esc(k)}</div><div class='v'>{_esc(v)}</div></div>"
        for k, v in cards
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <h1>{_esc(title)}</h1>
  <div class="meta">{_esc(repo)} · 由 orchestra 生成（所有模型输出均按不可信文本转义）</div>
  <div class="cards">{card_html}</div>
  <section>
    <h2>归并后结论</h2>
    {facts_table}
  </section>
  <section>
    <h2>分片执行</h2>
    {shard_table}
  </section>
</div>
</body>
</html>
"""


def render_csv(report: dict[str, Any]) -> str:
    facts = report.get("facts") or {}
    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
    writer.writerow(["key", "file", "line", "value"])
    for key in sorted(facts):
        file, line = _split_key(key)
        writer.writerow(
            [neutralize_formula(key), neutralize_formula(file), line, neutralize_formula(facts[key])]
        )
    return buf.getvalue()


def entities_escaped(texts: Iterable[str]) -> list[str]:
    return [html.escape(t, quote=True) for t in texts]

def main() -> None:
    import argparse
    import json
    from pathlib import Path

    ap = argparse.ArgumentParser(description="把扫描报告渲染成 HTML / CSV")
    ap.add_argument("--in", dest="src", required=True, help="live-scan 输出的 JSON")
    ap.add_argument("--out", help="HTML 输出路径，默认同名 .html")
    ap.add_argument("--csv", help="额外导出 CSV 的路径")
    ap.add_argument("--title", default="分片排查报告")
    args = ap.parse_args()

    data = json.loads(Path(args.src).read_text(encoding="utf-8"))
    report = dict(data.get("merged") or {})
    report.setdefault("repo", data.get("repo"))
    report["fanout"] = data.get("fanout") or {}

    dash = data.get("dashboard") or {}
    extra = {
        "token 合计": dash.get("avg_tokens_per_run") if isinstance(dash.get("avg_tokens_per_run"), int) else (data.get("fanout", {}).get("tokens") or 0),
        "墙钟(s)": round((data.get("fanout", {}).get("wall_ms") or 0) / 1000, 1),
        "模型": data.get("model", "-"),
    }

    html = render_html(report, title=args.title, extra_summary=extra)
    out = Path(args.out or Path(args.src).with_suffix(".html"))
    out.write_text(html, encoding="utf-8")
    print(f"HTML: {out}")
    if args.csv:
        Path(args.csv).write_text(render_csv(report), encoding="utf-8")
        print(f"CSV:  {args.csv}")


if __name__ == "__main__":
    main()
