"""指标汇总：把一批 TaskRun 压成看板要的那几个数。

刻意只算能指导决策的指标，不做"能算的都算"：
- 子任务失败率 / 降级占比：判断可靠性是否达标
- 单任务成本 / 墙钟分位：判断成本是否可控、是否存在长尾
- 冲突率：多分支结论打架的比例，多智能体特有的质量风险
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .merger import MergedReport
from .models import Status, TaskRun


def percentile(values: list[float], p: float) -> float:
    """最近秩法分位，样本少时比插值更稳。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    k = max(1, min(len(ordered), math.ceil(p / 100 * len(ordered))))
    return ordered[k - 1]


@dataclass
class Dashboard:
    runs: int = 0
    subtasks: int = 0
    failed_subtasks: int = 0
    degraded_subtasks: int = 0
    degraded_runs: int = 0
    conflicts: int = 0
    unresolved_conflicts: int = 0
    total_tokens: int = 0
    wall_ms: list[float] = field(default_factory=list)
    subtask_ms: list[float] = field(default_factory=list)

    @property
    def failure_rate(self) -> float:
        return self.failed_subtasks / self.subtasks if self.subtasks else 0.0

    @property
    def degrade_rate(self) -> float:
        return self.degraded_runs / self.runs if self.runs else 0.0

    @property
    def conflict_rate(self) -> float:
        return self.conflicts / self.runs if self.runs else 0.0

    @property
    def unresolved_rate(self) -> float:
        return self.unresolved_conflicts / self.conflicts if self.conflicts else 0.0

    @property
    def avg_tokens_per_run(self) -> float:
        return self.total_tokens / self.runs if self.runs else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "runs": self.runs,
            "subtasks": self.subtasks,
            "failure_rate": round(self.failure_rate, 3),
            "degrade_rate": round(self.degrade_rate, 3),
            "conflict_rate": round(self.conflict_rate, 3),
            "unresolved_conflict_rate": round(self.unresolved_rate, 3),
            "avg_tokens_per_run": round(self.avg_tokens_per_run, 1),
            "wall_ms": {
                "p50": round(percentile(self.wall_ms, 50), 1),
                "p95": round(percentile(self.wall_ms, 95), 1),
                "max": round(max(self.wall_ms), 1) if self.wall_ms else 0.0,
            },
            "subtask_ms": {
                "p50": round(percentile(self.subtask_ms, 50), 1),
                "p95": round(percentile(self.subtask_ms, 95), 1),
            },
        }


def aggregate(
    runs: Iterable[TaskRun], reports: Iterable[MergedReport] | None = None
) -> Dashboard:
    dash = Dashboard()
    for run in runs:
        dash.runs += 1
        dash.total_tokens += run.total_tokens
        dash.wall_ms.append(run.wall_ms)
        if run.degraded:
            dash.degraded_runs += 1
        for r in run.results:
            dash.subtasks += 1
            dash.subtask_ms.append(r.elapsed_ms)
            if r.status is Status.DEGRADED:
                dash.degraded_subtasks += 1
            elif r.status not in (Status.OK, Status.SKIPPED):
                dash.failed_subtasks += 1

    for rep in reports or []:
        dash.conflicts += len(rep.conflicts)
        dash.unresolved_conflicts += len(rep.unresolved)
    return dash


def render(dash: Dashboard) -> str:
    d = dash.to_dict()
    return (
        f"runs={d['runs']} subtasks={d['subtasks']} "
        f"失败率={d['failure_rate']:.1%} 降级率={d['degrade_rate']:.1%} "
        f"冲突率={d['conflict_rate']:.1%}(未裁决 {d['unresolved_conflict_rate']:.0%}) "
        f"单任务成本={d['avg_tokens_per_run']} token "
        f"墙钟 p50/p95={d['wall_ms']['p50']}/{d['wall_ms']['p95']}ms"
    )


_PROM_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")


def _prom_help(text: str) -> str:
    """HELP 文本只转义反斜杠与换行（引号在 HELP 里无需转义）。"""
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _prom_escape_label(value: str) -> str:
    """标签值转义：反斜杠、双引号、换行。"""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_number(value: float) -> str:
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.6g}"


def to_prometheus(dash: Dashboard, *, prefix: str = "orchestra") -> str:
    """把 Dashboard 渲染成 Prometheus 文本格式（exposition 0.0.4，零依赖）。

    - 计数类指标以 ``_total`` 结尾，TYPE 为 counter；比率/平均/分位为 gauge
    - 分位用 ``{quantile="0.5"}`` 标签（与 ``percentile`` 同一最近秩算法，样本空时为 0）
    - ``prefix`` 必须匹配 ``[a-zA-Z_:][a-zA-Z0-9_:]*``，非法直接 ValueError，
      避免脏前缀拼进指标名把整个抓取页搞坏
    """
    if not isinstance(prefix, str) or not _PROM_NAME.fullmatch(prefix):
        raise ValueError(f"非法的 Prometheus 指标前缀：{prefix!r}")
    lines: list[str] = []

    def emit(
        name: str, help_text: str, kind: str, samples: list[tuple[str, float]]
    ) -> None:
        full = f"{prefix}_{name}"
        lines.append(f"# HELP {full} {_prom_help(help_text)}")
        lines.append(f"# TYPE {full} {kind}")
        for labels, value in samples:
            lines.append(f"{full}{labels} {_prom_number(value)}")

    def quantiles(values: list[float], qs: tuple[float, ...]) -> list[tuple[str, float]]:
        return [(f'{{quantile="{q:g}"}}', percentile(values, q * 100)) for q in qs]

    emit("runs_total", "已完成 run 总数", "counter", [("", dash.runs)])
    emit("subtasks_total", "已执行子任务总数", "counter", [("", dash.subtasks)])
    emit("subtasks_failed_total", "失败子任务数", "counter", [("", dash.failed_subtasks)])
    emit("subtasks_degraded_total", "降级子任务数", "counter", [("", dash.degraded_subtasks)])
    emit("runs_degraded_total", "发生降级的 run 数", "counter", [("", dash.degraded_runs)])
    emit("conflicts_total", "结论冲突数", "counter", [("", dash.conflicts)])
    emit("conflicts_unresolved_total", "未裁决冲突数", "counter", [("", dash.unresolved_conflicts)])
    emit("tokens_total", "累计消耗 token 数", "counter", [("", dash.total_tokens)])
    emit("subtask_failure_rate", "子任务失败率（0-1）", "gauge", [("", dash.failure_rate)])
    emit("run_degrade_rate", "run 降级率（0-1）", "gauge", [("", dash.degrade_rate)])
    emit("conflict_rate", "run 冲突率（0-1）", "gauge", [("", dash.conflict_rate)])
    emit(
        "unresolved_conflict_rate",
        "冲突未裁决率（0-1）",
        "gauge",
        [("", dash.unresolved_rate)],
    )
    emit("avg_tokens_per_run", "单 run 平均 token", "gauge", [("", dash.avg_tokens_per_run)])
    emit(
        "run_wall_ms",
        "单次 run 墙钟耗时（毫秒，最近秩分位）",
        "gauge",
        quantiles(dash.wall_ms, (0.5, 0.95, 1.0)),
    )
    emit(
        "subtask_elapsed_ms",
        "子任务耗时（毫秒，最近秩分位）",
        "gauge",
        quantiles(dash.subtask_ms, (0.5, 0.95)),
    )
    return "\n".join(lines) + "\n"
