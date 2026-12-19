"""回归集：把典型任务与故障样本固化成 fixture，变更后批量回放。

指标四项，对应 checklist 第 5 节：成功率、关键词覆盖率（质量代理）、
token 成本、墙钟。与上一版快照比对，超阈值即判定回退。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import Status, Subtask, SubtaskKind, TaskRun


@dataclass
class Case:
    id: str
    scenario: str
    subtasks: list[Subtask]
    expect_keywords: list[str] = field(default_factory=list)
    expect_status: str = "ok"
    description: str = ""
    # {role: {fail_times / fatal / hang_s}}，用于故障样本注入
    faults: dict[str, dict[str, Any]] = field(default_factory=dict)
    # {"seconds": 1.0} 覆盖默认预算，故障样本用更紧的墙钟
    limits: dict[str, float] = field(default_factory=dict)
    # auto / deny / timeout，对应审批闸门的三类结果
    gate: str = "none"
    approval_timeout_s: float = 300.0
    # {"max_inflight_per_tenant": 1, "max_subtasks_per_task": 2}
    quota: dict[str, int] = field(default_factory=dict)
    # 连续跑几轮，>1 时打开 checkpoint 验证续跑
    runs: int = 1
    min_resumed: int = 0
    expect_error_codes: list[str] = field(default_factory=list)
    # {role: {key: value}}：让指定角色给出互相矛盾的结论，用于把归并的
    # 冲突判定纳入回归——冲突检测失效时，两条相反的"事实"会并列输出
    claims: dict[str, dict[str, str]] = field(default_factory=dict)
    # 归并后至少要有多少个冲突；0 表示不校验
    expect_min_conflicts: int = 0
    # 归并后必须是零条事实：验证"没找到"不会被当成"没跑"或被凑数
    expect_no_findings: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Case:
        return cls(
            id=data["id"],
            scenario=data.get("scenario", "fanout"),
            subtasks=[
                Subtask(
                    id=s["id"],
                    kind=SubtaskKind(s.get("kind", "research")),
                    input=s["input"],
                    required=s.get("required", True),
                    role=s.get("role", "worker"),
                    requires_approval=s.get("requires_approval", False),
                )
                for s in data["subtasks"]
            ],
            expect_keywords=data.get("expect_keywords", []),
            expect_status=data.get("expect_status", "ok"),
            description=data.get("description", ""),
            faults=data.get("faults", {}),
            limits=data.get("limits", {}),
            gate=data.get("gate", "none"),
            approval_timeout_s=data.get("approval_timeout_s", 300.0),
            quota=data.get("quota", {}),
            runs=data.get("runs", 1),
            min_resumed=data.get("min_resumed", 0),
            expect_error_codes=data.get("expect_error_codes", []),
            claims=data.get("claims", {}),
            expect_min_conflicts=data.get("expect_min_conflicts", 0),
            expect_no_findings=data.get("expect_no_findings", False),
        )


def load_cases(path: str | Path) -> list[Case]:
    cases: list[Case] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("//"):
            cases.append(Case.from_dict(json.loads(line)))
    return cases


@dataclass
class CaseMetrics:
    case_id: str
    ok: bool
    status: str
    keyword_coverage: float
    tokens: int
    wall_ms: int
    failed_subtasks: int
    resumed: int = 0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "ok": self.ok,
            "status": self.status,
            "keyword_coverage": round(self.keyword_coverage, 3),
            "tokens": self.tokens,
            "wall_ms": self.wall_ms,
            "failed_subtasks": self.failed_subtasks,
            "resumed": self.resumed,
            "notes": self.notes,
        }


@dataclass
class SuiteMetrics:
    variant: str
    cases: list[CaseMetrics] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        return sum(1 for c in self.cases if c.ok) / len(self.cases) if self.cases else 0.0

    @property
    def avg_coverage(self) -> float:
        return (
            sum(c.keyword_coverage for c in self.cases) / len(self.cases)
            if self.cases
            else 0.0
        )

    @property
    def total_tokens(self) -> int:
        return sum(c.tokens for c in self.cases)

    @property
    def total_wall_ms(self) -> int:
        return sum(c.wall_ms for c in self.cases)

    def to_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "success_rate": round(self.success_rate, 3),
            "avg_coverage": round(self.avg_coverage, 3),
            "total_tokens": self.total_tokens,
            "total_wall_ms": self.total_wall_ms,
            "cases": [c.to_dict() for c in self.cases],
        }


def score_case(case: Case, run: TaskRun, report=None) -> CaseMetrics:
    joined = " ".join(r.summary for r in run.results)
    hit = sum(1 for kw in case.expect_keywords if kw in joined)
    coverage = hit / len(case.expect_keywords) if case.expect_keywords else 1.0
    failed = sum(1 for r in run.results if r.status not in (Status.OK, Status.DEGRADED))
    resumed = sum(1 for r in run.results if r.resumed)
    codes = {r.error_code for r in run.results if r.error_code}

    notes: list[str] = []
    if run.status.value != case.expect_status:
        notes.append(f"状态 {run.status.value} != {case.expect_status}")
    if resumed < case.min_resumed:
        notes.append(f"续跑 {resumed} < {case.min_resumed}")
    missing = [c for c in case.expect_error_codes if c not in codes]
    if missing:
        notes.append(f"缺少错误码 {missing}（实际 {sorted(codes)}）")
    if report is not None:
        if case.expect_min_conflicts and len(report.conflicts) < case.expect_min_conflicts:
            notes.append(
                f"冲突数 {len(report.conflicts)} < {case.expect_min_conflicts}"
            )
        if case.expect_no_findings and report.facts:
            notes.append(f"期望零条事实，实际 {len(report.facts)} 条")

    return CaseMetrics(
        case_id=case.id,
        ok=not notes,
        status=run.status.value,
        keyword_coverage=coverage,
        tokens=run.total_tokens,
        wall_ms=run.wall_ms,
        failed_subtasks=failed,
        resumed=resumed,
        notes=notes,
    )


# --- 阈值与回退判定 ------------------------------------------------------
@dataclass
class Thresholds:
    max_token_growth: float = 0.10     # 成本涨幅上限 10%
    max_wall_growth: float = 0.20      # 墙钟涨幅上限 20%
    max_success_drop: float = 0.02     # 成功率下降上限 2pp
    max_coverage_drop: float = 0.02    # 覆盖率下降上限 2pp


def compare(
    current: SuiteMetrics, baseline: dict[str, Any], th: Thresholds | None = None
) -> list[str]:
    """返回回退项列表，空列表表示无回退。

    只比基线里也存在的那批 case：新增样本不该被算成"成本上涨"——
    否则每加一条用例都会触发假回退，最后只能靠手改基线绕过，
    回退判定就形同虚设。
    """
    th = th or Thresholds()
    problems: list[str] = []

    base_ids = {c["case_id"] for c in baseline.get("cases", [])}
    if base_ids:
        current = SuiteMetrics(
            current.variant, [c for c in current.cases if c.case_id in base_ids]
        )

    if current.success_rate < baseline["success_rate"] - th.max_success_drop:
        problems.append(
            f"成功率回退: {baseline['success_rate']:.3f} → {current.success_rate:.3f}"
        )
    if current.avg_coverage < baseline["avg_coverage"] - th.max_coverage_drop:
        problems.append(
            f"覆盖率回退: {baseline['avg_coverage']:.3f} → {current.avg_coverage:.3f}"
        )

    base_tokens = baseline["total_tokens"] or 1
    token_growth = (current.total_tokens - base_tokens) / base_tokens
    if token_growth > th.max_token_growth:
        problems.append(
            f"token 成本上涨 {token_growth:.1%}: {base_tokens} → {current.total_tokens}"
        )

    base_wall = baseline["total_wall_ms"] or 1
    wall_growth = (current.total_wall_ms - base_wall) / base_wall
    if wall_growth > th.max_wall_growth:
        problems.append(
            f"墙钟上涨 {wall_growth:.1%}: {base_wall}ms → {current.total_wall_ms}ms"
        )
    return problems


def common_subset(
    a: SuiteMetrics, b: SuiteMetrics
) -> tuple[SuiteMetrics, SuiteMetrics]:
    """只保留两个变体都跑过的用例，避免"12 个 vs 5 个"这种不对等比较。"""
    ids = {c.case_id for c in a.cases} & {c.case_id for c in b.cases}
    return (
        SuiteMetrics(a.variant, [c for c in a.cases if c.case_id in ids]),
        SuiteMetrics(b.variant, [c for c in b.cases if c.case_id in ids]),
    )


def save_baseline(path: str | Path, metrics: SuiteMetrics) -> None:
    Path(path).write_text(
        json.dumps(metrics.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_baseline(path: str | Path) -> dict[str, Any] | None:
    p = Path(path)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))