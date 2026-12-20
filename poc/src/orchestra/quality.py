"""findings 质量抽检：确定性抽样 → 人工标注表 → 准确率 + 置信度校准。

到目前为止所有"质量"指标都是代理指标（关键词覆盖率、冲突数、agreements 数），
**没有一条回答"这条结论对不对"**。这个模块把"准确率"变成可以算出来的东西：

1. ``load_recordings`` 从真实模型输出（``fixtures/live-recordings/*.json``）里
   读出全部 findings；
2. ``sample`` 按 key 排序后确定性抽样——同一个 seed 抽到同一批，报告可复现；
3. ``export_label_sheet`` 写成 CSV，``label`` 列留空给人填 ``correct`` / ``wrong``；
4. ``score`` 读回标注算：总体准确率（precision）、按置信度分桶的校准、
   按 shard 的分布。空 label 不计入分母。

准确率的口径是**抽检样本中被标为 correct 的比例**，即 precision 的抽样子集估计；
recall 不在这个口径里（要靠穷举/对照标注才知道），文档里别混着说。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LABEL_TRUE = {"correct", "1", "true", "y", "yes", "对"}
LABEL_FALSE = {"wrong", "0", "false", "n", "no", "错"}

SHEET_COLUMNS = ["finding_id", "shard", "key", "value", "confidence", "label", "note"]


@dataclass(frozen=True)
class Finding:
    finding_id: str
    shard: str
    key: str
    value: str
    confidence: float

    def to_row(self) -> dict[str, str]:
        return {
            "finding_id": self.finding_id,
            "shard": self.shard,
            "key": self.key,
            "value": self.value,
            "confidence": f"{self.confidence:.2f}",
            "label": "",
            "note": "",
        }


def _parse_item(shard: str, idx: int, item: Any) -> Finding | None:
    """一条 finding 字典 → Finding；缺 key / value 或不是 dict 的条目跳过。"""
    if not isinstance(item, dict):
        return None
    key = str(item.get("key") or "").strip()
    value = str(item.get("value") or "").strip()
    if not key or not value:
        return None
    try:
        conf = float(item.get("confidence", 1.0))
    except (TypeError, ValueError):
        conf = 1.0
    return Finding(finding_id=f"{shard}#{idx}", shard=shard, key=key, value=value, confidence=conf)


def load_recordings(path: str | Path) -> list[Finding]:
    """读录音目录（或单个文件）。response 是一段 JSON 字符串：summary + findings。"""
    p = Path(path)
    files = sorted(p.glob("*.json")) if p.is_dir() else [p]
    out: list[Finding] = []
    for f in files:
        rec = json.loads(f.read_text(encoding="utf-8"))
        shard = str(rec.get("shard") or f.stem)
        try:
            payload = json.loads(rec.get("response") or "{}")
        except json.JSONDecodeError:
            continue
        for i, item in enumerate(payload.get("findings") or []):
            finding = _parse_item(shard, i, item)
            if finding is not None:
                out.append(finding)
    return out


def load_report(path: str | Path) -> list[Finding]:
    """读 ``live_scan.py`` 输出的扫描报告（``reports/live-scan-*.json``）。

    结构与录音不同：findings 在 ``fanout.results[].findings[]``，shard 名是
    ``subtask_id``。抽检直接对扫描报告里的原始分片结论做，不走 merged——
    合并只保留投票胜出的 key，抽检要的是"模型原话准不准"。
    """
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    results = (payload.get("fanout") or {}).get("results") or []
    out: list[Finding] = []
    for res in results:
        if not isinstance(res, dict):
            continue
        shard = str(res.get("subtask_id") or "unknown")
        for i, item in enumerate(res.get("findings") or []):
            finding = _parse_item(shard, i, item)
            if finding is not None:
                out.append(finding)
    return out


def sample(findings: list[Finding], n: int, seed: int = 0) -> list[Finding]:
    """确定性抽样：先按 (key, shard) 排序，再用 seed 抽 n 条。

    排序是为了不受录入顺序影响——同一批 findings 无论怎么排序，同一 seed 抽到的
    都是同一批人，抽检结果才能跨版本比较。
    """
    ordered = sorted(findings, key=lambda f: (f.key, f.shard, f.finding_id))
    if n >= len(ordered) or n <= 0:
        return ordered
    picked = random.Random(seed).sample(ordered, n)
    return sorted(picked, key=lambda f: (f.key, f.shard, f.finding_id))


def export_label_sheet(findings: list[Finding], out_path: str | Path) -> Path:
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SHEET_COLUMNS)
        writer.writeheader()
        for f in findings:
            writer.writerow(f.to_row())
    return p


def parse_label(raw: str | None) -> bool | None:
    """返回 None 表示未标注（空或无法识别的值都不计入分母）。"""
    text = (raw or "").strip().lower()
    if text in LABEL_TRUE:
        return True
    if text in LABEL_FALSE:
        return False
    return None


def _bucket(conf: float) -> str:
    lo = int(max(0.0, min(0.999, conf)) * 10) * 10
    return f"{lo}-{lo + 10}%"


def wilson_interval(correct: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    """准确率的 Wilson 95% 置信区间（小样本比正态近似稳）；``total<=0`` 返回 None。"""
    if total <= 0:
        return None
    if correct < 0 or correct > total:
        raise ValueError("correct 必须在 [0, total] 内")
    p = correct / total
    z2 = z * z
    denom = 1 + z2 / total
    center = (p + z2 / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / denom
    return (round(max(0.0, center - half), 4), round(min(1.0, center + half), 4))


def score(rows: list[dict[str, str]]) -> dict[str, Any]:
    labeled = 0
    correct = 0
    by_conf: dict[str, dict[str, int]] = {}
    conf_sums: dict[str, float] = {}  # 每个桶的置信度之和，算 ECE 用实际均值而不是桶中点
    by_shard: dict[str, dict[str, int]] = {}
    brier_sum = 0.0  # Brier 分数：mean((置信度 - 实际对错)^2)，对高置信度错误惩罚更重
    brier_n = 0

    for row in rows:
        label = parse_label(row.get("label"))
        if label is None:
            continue
        labeled += 1
        is_ok = 1 if label else 0
        correct += is_ok
        conf = row.get("confidence") or "1.0"
        conf_value: float | None
        try:
            conf_value = max(0.0, min(1.0, float(conf)))
        except (TypeError, ValueError):
            conf_value = None
        bucket = _bucket(conf_value) if conf_value is not None else "?"
        b = by_conf.setdefault(bucket, {"labeled": 0, "correct": 0})
        b["labeled"] += 1
        b["correct"] += is_ok
        if conf_value is not None:
            conf_sums[bucket] = conf_sums.get(bucket, 0.0) + conf_value
            brier_sum += (conf_value - is_ok) ** 2
            brier_n += 1
        s = by_shard.setdefault(row.get("shard") or "?", {"labeled": 0, "correct": 0})
        s["labeled"] += 1
        s["correct"] += is_ok

    # 期望校准误差 ECE：按桶加权 |桶内准确率 - 桶内平均置信度|（无置信度值的行不参与）；
    # 最大校准误差 MCE：各桶 |准确率 - 平均置信度| 的最大值（最差桶，不被样本多的好桶稀释）
    ece_num = 0.0
    ece_n = 0
    gaps: list[float] = []
    for bucket, v in by_conf.items():
        if bucket == "?" or v["labeled"] == 0:
            continue
        mean_conf = conf_sums.get(bucket, 0.0) / v["labeled"]
        acc = v["correct"] / v["labeled"]
        gap = abs(acc - mean_conf)
        gaps.append(gap)
        ece_num += v["labeled"] * gap
        ece_n += v["labeled"]
    ece = round(ece_num / ece_n, 4) if ece_n else None
    mce = round(max(gaps), 4) if gaps else None
    brier = round(brier_sum / brier_n, 4) if brier_n else None

    def _rate(d: dict[str, int]) -> float:
        return d["correct"] / d["labeled"] if d["labeled"] else 0.0

    return {
        "total": len(rows),
        "labeled": labeled,
        "unlabeled": len(rows) - labeled,
        "correct": correct,
        "accuracy": correct / labeled if labeled else None,
        "accuracy_ci95": wilson_interval(correct, labeled),
        "ece": ece,
        "mce": mce,
        "brier": brier,
        "by_confidence": {
            k: {**v, "accuracy": round(_rate(v), 4)} for k, v in sorted(by_conf.items())
        },
        "by_shard": {
            k: {**v, "accuracy": round(_rate(v), 4)} for k, v in sorted(by_shard.items())
        },
    }


def load_sheet(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def render_report(metrics: dict[str, Any]) -> str:
    if not metrics["labeled"]:
        return (
            f"标注 {metrics['labeled']}/{metrics['total']} 条——还没有可计算的准确率。"
            "把 label 列填上 correct / wrong 再跑 --score。"
        )
    ci = metrics.get("accuracy_ci95")
    ci_text = f"，95% CI {ci[0]:.0%}–{ci[1]:.0%}" if ci else ""
    summary = (
        f"已标注 {metrics['labeled']}/{metrics['total']} 条 · "
        f"准确率 {metrics['accuracy']:.0%}（{metrics['correct']}/{metrics['labeled']}{ci_text}）"
    )
    lines = [summary]
    ece = metrics.get("ece")
    if ece is not None:
        lines.append(f"置信度校准 ECE {ece:.0%}（0 最好；越大说明置信度越不可信）")
    mce = metrics.get("mce")
    if mce is not None:
        lines.append(f"最大校准误差 MCE {mce:.0%}（最差桶的 |准确率 - 平均置信度|，不被好桶稀释）")
    brier = metrics.get("brier")
    if brier is not None:
        lines.append(f"Brier 分数 {brier:.3f}（0 最好；0.25 相当于瞎猜；高置信度出错惩罚更重）")
    lines.append("按置信度分桶（校准：置信度 0.9 的桶里实际对不对）:")
    for bucket, v in metrics["by_confidence"].items():
        lines.append(f"  {bucket:<8} n={v['labeled']:<3} correct={v['correct']:<3} {v['accuracy']:.0%}")
    if metrics["by_shard"]:
        lines.append("按 shard:")
        for shard, v in metrics["by_shard"].items():
            lines.append(f"  {shard:<10} n={v['labeled']:<3} correct={v['correct']:<3} {v['accuracy']:.0%}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="findings 质量抽检")
    parser.add_argument("--recordings", default="fixtures/live-recordings")
    parser.add_argument(
        "--report", default="", help="live_scan 报告路径（reports/live-scan-*.json），给了就替代 --recordings"
    )
    parser.add_argument("--n", type=int, default=10, help="抽多少条（默认全取）")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--export", default="", help="导出标注表到 CSV")
    parser.add_argument("--score", default="", help="读回已标注 CSV 算准确率")
    parser.add_argument("--json-out", default="", help="配合 --score：把评分指标写成 JSON（自动建父目录）")
    parser.add_argument("--max-ece", type=float, default=None, help="配合 --score：ECE 超过该值退出码 1（[0,1]）")
    parser.add_argument("--max-mce", type=float, default=None, help="配合 --score：MCE 超过该值退出码 1（[0,1]）")
    args = parser.parse_args(argv)

    if args.json_out and not args.score:
        parser.error("--json-out 需要配合 --score 使用")
    if (args.max_ece is not None or args.max_mce is not None) and not args.score:
        parser.error("--max-ece / --max-mce 需要配合 --score 使用")
    for name, value in (("--max-ece", args.max_ece), ("--max-mce", args.max_mce)):
        if value is not None and not 0.0 <= value <= 1.0:
            parser.error(f"{name} 必须在 [0, 1] 内")
    if args.score:
        rows = load_sheet(args.score)
        metrics = score(rows)
        print(render_report(metrics))
        if args.json_out:
            out = Path(args.json_out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        failures: list[str] = []
        ece, mce = metrics.get("ece"), metrics.get("mce")
        if args.max_ece is not None and ece is not None and ece > args.max_ece:
            failures.append(f"ECE {ece:.4f} > {args.max_ece}")
        if args.max_mce is not None and mce is not None and mce > args.max_mce:
            failures.append(f"MCE {mce:.4f} > {args.max_mce}")
        if failures:
            print("校准门禁未通过：" + "；".join(failures), file=sys.stderr)
            return 1
        return 0

    findings = load_report(args.report) if args.report else load_recordings(args.recordings)
    picked = sample(findings, args.n, args.seed)
    out = args.export or "quality-sheet.csv"
    path = export_label_sheet(picked, out)
    print(f"共 {len(findings)} 条 findings，抽 {len(picked)} 条 → {path}")
    print("把 label 列填成 correct / wrong 后：python -m orchestra.quality --score " + str(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())