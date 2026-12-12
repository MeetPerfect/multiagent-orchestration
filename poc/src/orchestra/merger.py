"""归并与冲突裁决。

多分支最大的坑不是慢，而是**结论打架**：两个分支对同一个 key 给出不同
value，直接拼在一起就是把矛盾交给下游。这里按"置信度加权的多数票"裁决，
裁决不了就显式标记 unresolved，让调用方决定是重跑、降级还是转人工。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .models import Status, SubtaskResult

# 前两名得分差距小于该值即视为裁决不了（经验值，按业务调）
TIE_MARGIN = 0.15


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
class MergedReport:
    task_id: str
    sections: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)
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
            "unresolved": self.unresolved,
            "degraded": self.degraded,
        }


def merge_results(
    task_id: str,
    results: list[SubtaskResult],
    *,
    tie_margin: float = TIE_MARGIN,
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
            key = str(f.get("key") or "").strip()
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
            confidence = max(0.0, confidence)
            candidate = {
                "subtask_id": r.subtask_id,
                "value": value,
                "confidence": confidence,
            }
            existing = per_key.get(key)
            if existing is None or confidence > existing["confidence"]:
                per_key[key] = candidate
        for key, candidate in per_key.items():
            grouped.setdefault(key, []).append(candidate)

    for key, candidates in grouped.items():
        values = {c["value"] for c in candidates}
        if len(values) == 1:
            report.facts[key] = candidates[0]["value"]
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