"""归并与冲突裁决。

多分支最大的坑不是慢，而是**结论打架**：两个分支对同一个 key 给出不同
value，直接拼在一起就是把矛盾交给下游。这里按"置信度加权的多数票"裁决，
裁决不了就显式标记 unresolved，让调用方决定是重跑、降级还是转人工。
"""

from __future__ import annotations

import math
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .models import Status, SubtaskResult

# 前两名得分差距小于该值即视为裁决不了（经验值，按业务调）
TIE_MARGIN = 0.15

# 同一文件内行号相差不超过该值，视为在说同一处问题。
# 模型引用行号经常偏 3~5 行（函数签名 vs 函数体、注释 vs 赋值），
# 严格按 key 相等去重会把同一缺陷拆成多条，冲突率也因此被高估。
LINE_TOLERANCE = 5

_KEY_RE = re.compile(r"^(?P<prefix>[^:]+):(?P<file>.+):(?P<line>\d+)$")

# 置信度的合法区间：模型偶尔输出 100、-3、NaN，不钳住就能一票定胜负
CONFIDENCE_RANGE = (0.0, 1.0)


def normalize_key(raw: Any) -> str:
    """把 key 收敛成同一个写法：全角转半角、去首尾空白、合并内部空白、忽略大小写。

    不做这一步，`Auth.java:30` 和 `auth.java:30`、`Issue：30` 和 `Issue:30` 会被
    当成三个 key，同一处缺陷既不触发冲突检测也不互相印证。
    """
    text = unicodedata.normalize("NFKC", str(raw or ""))
    return " ".join(text.split()).casefold()


@dataclass
class Conflict:
    key: str
    candidates: list[dict[str, Any]]  # [{subtask_id, value, confidence}]
    winner: str | None = None
    resolved: bool = False
    scores: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "candidates": self.candidates,
            "winner": self.winner,
            "resolved": self.resolved,
            "scores": {k: round(v, 2) for k, v in self.scores.items()},
        }


@dataclass
class Agreement:
    """多个分支指到同一处（文件相同、行号相近），说法不同但也算互相印证。"""

    key: str
    merged_from: list[str]
    value: str
    branches: list[str]
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "merged_from": self.merged_from,
            "value": self.value,
            "branches": self.branches,
            "confidence": round(self.confidence, 2),
        }


@dataclass
class MergedReport:
    task_id: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)
    agreements: list[Agreement] = field(default_factory=list)
    degraded: bool = False

    @property
    def unresolved(self) -> list[str]:
        return [c.key for c in self.conflicts if not c.resolved]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "sections": self.sections,
            "facts": self.facts,
            "conflicts": [c.to_dict() for c in self.conflicts],
            "agreements": [a.to_dict() for a in self.agreements],
            "unresolved": self.unresolved,
            "degraded": self.degraded,
        }


def cluster_keys(keys: list[str], tolerance: int = LINE_TOLERANCE) -> dict[str, str]:
    """把"同文件 + 行号相近"的 key 归到同一个 canonical key。

    canonical 取该簇里行号最小的那个原始 key，保证结果稳定可复现。
    """
    parsed: dict[str, tuple[str, str, int]] = {}
    for key in keys:
        m = _KEY_RE.match(key)
        if m:
            parsed[key] = (m.group("prefix"), m.group("file"), int(m.group("line")))

    groups: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for key, (prefix, file, line) in parsed.items():
        groups.setdefault((prefix, file), []).append((line, key))

    mapping = {key: key for key in keys if key not in parsed}
    for items in groups.values():
        items.sort()
        cluster_start = items[0]
        prev = items[0][0]
        for line, key in items:
            if line - prev > tolerance:
                cluster_start = (line, key)
            prev = line
            mapping[key] = cluster_start[1]
    return mapping


def merge_results(
    task_id: str,
    results: list[SubtaskResult],
    *,
    tie_margin: float = TIE_MARGIN,
    line_tolerance: int = LINE_TOLERANCE,
) -> MergedReport:
    """合并子任务结果并裁决冲突。

    只采纳成功结果（OK / DEGRADED）的 findings；失败分支不参与投票，
    否则"没跑出结论"会被误当成一票反对。
    """
    report = MergedReport(task_id=task_id)

    for r in results:
        report.sections.append(
            {
                "subtask_id": r.subtask_id,
                "status": r.status.value,
                "summary": r.summary,
                "artifact_ref": r.artifact_ref,
            }
        )

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in results:
        if r.status not in (Status.OK, Status.DEGRADED):
            continue
        # 同一分支对同一 key 只计一票（取置信度最高的一条），防止重复 findings 刷票
        per_key: dict[str, dict[str, Any]] = {}
        for f in r.findings or []:
            key = normalize_key(f.get("key"))
            value = str(f.get("value", "")).strip()
            if not key or not value:
                continue
            try:
                confidence = float(f.get("confidence", 1.0))
            except (TypeError, ValueError):
                confidence = 1.0
            if not math.isfinite(confidence):
                # NaN/无穷会让打分排序不可预测，按无置信度处理
                confidence = 0.0
            # 双向钳制：100 会被压到 1.0，否则单个分支靠一个离谱数字就能压掉所有反对票
            low, high = CONFIDENCE_RANGE
            confidence = max(low, min(high, confidence))
            candidate = {
                "subtask_id": r.subtask_id,
                "value": value,
                "confidence": confidence,
            }
            existing = per_key.get(key)
            if existing is None or confidence > existing["confidence"]:
                per_key[key] = candidate
        for key, candidate in per_key.items():
            candidate = dict(candidate)
            candidate["origin"] = key
            grouped.setdefault(key, []).append(candidate)

    # 行号相近的 key 视为同一处：先聚类再投票，否则同一缺陷会被拆成两条事实
    mapping = cluster_keys(list(grouped), line_tolerance)
    clustered: dict[str, list[dict[str, Any]]] = {}
    for key, candidates in grouped.items():
        clustered.setdefault(mapping[key], []).extend(candidates)

    for key, candidates in clustered.items():
        values = {c["value"] for c in candidates}
        if len(values) == 1:
            report.facts[key] = candidates[0]["value"]
            continue

        origins = {c["origin"] for c in candidates}
        if len(origins) > 1:
            # 不同分支指到同一处的相邻行：属于互相印证，不是矛盾，取最高置信度的说法
            best = max(candidates, key=lambda c: c["confidence"])
            report.facts[key] = best["value"]
            report.agreements.append(
                Agreement(
                    key=key,
                    merged_from=sorted(origins),
                    value=best["value"],
                    branches=sorted({c["subtask_id"] for c in candidates}),
                    confidence=best["confidence"],
                )
            )
            continue

        scores: dict[str, float] = {}
        for c in candidates:
            scores[c["value"]] = scores.get(c["value"], 0.0) + c["confidence"]
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        conflict = Conflict(
            key=key, candidates=candidates, scores=dict(scores)
        )
        if len(ranked) > 1 and ranked[0][1] - ranked[1][1] < tie_margin:
            conflict.resolved = False
            conflict.winner = None
        else:
            conflict.resolved = True
            conflict.winner = ranked[0][0]
            report.facts[key] = ranked[0][0]

        report.conflicts.append(conflict)

    if report.unresolved:
        report.degraded = True
    return report