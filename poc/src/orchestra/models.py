"""任务与结果的统一数据结构。

子 agent 只回传结构化摘要，不回传完整对话——父上下文不被污染，
成本也可控。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Status(str, Enum):
    OK = "ok"
    DEGRADED = "degraded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    SKIPPED = "skipped"


class SubtaskKind(str, Enum):
    RESEARCH = "research"
    CODE_SCAN = "code_scan"
    DRAFT = "draft"
    VERIFY = "verify"


@dataclass(frozen=True)
class Subtask:
    """一个可独立执行的子任务。

    required=False 表示失败后可降级，整体仍返回部分结果。
    """

    id: str
    kind: SubtaskKind
    input: str
    required: bool = True
    role: str = "worker"
    # 高危操作（写库、发消息、下单）必须为 True，执行前挂审批
    requires_approval: bool = False
    # 结论的"出处版本"：换模型、改 prompt 后旧缓存必须失效，否则会拿旧结论
    # 当新结果用，且新旧结论会混在同一个 bucket 里
    model_id: str = ""
    prompt_version: str = ""

    def input_hash(self) -> str:
        raw = json.dumps(
            {"kind": self.kind.value, "input": self.input},
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def idempotency_key(self, task_id: str) -> str:
        # 带上 role：同 kind 同输入、不同角色是两个不同的子任务，不能串缓存
        base = f"{task_id}:{self.role}:{self.kind.value}:{self.input_hash()}"
        # 版本段只在调用方显式给出版本时才拼，没给就保持原 key——
        # 不给出处信息的调用方不该被迫改动 key，也不该被静默当成"版本已变"
        if self.model_id or self.prompt_version:
            return f"{base}:{self.model_id or '-'}@{self.prompt_version or '-'}"
        return base


@dataclass
class SubtaskResult:
    """子任务回传结构，字段刻意保持最小。"""

    subtask_id: str
    status: Status
    summary: str = ""
    artifact_ref: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    tokens: int = 0
    tool_calls: int = 0
    elapsed_ms: int = 0
    attempts: int = 0
    from_cache: bool = False
    resumed: bool = False
    # 结构化结论：[{key, value, confidence}]，供归并阶段做冲突裁决
    findings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "status": self.status.value,
            "summary": self.summary,
            "artifact_ref": self.artifact_ref,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "tokens": self.tokens,
            "tool_calls": self.tool_calls,
            "elapsed_ms": self.elapsed_ms,
            "attempts": self.attempts,
            "from_cache": self.from_cache,
            "resumed": self.resumed,
            "findings": self.findings,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SubtaskResult:
        return cls(
            subtask_id=data["subtask_id"],
            status=Status(data["status"]),
            summary=data.get("summary", ""),
            artifact_ref=data.get("artifact_ref"),
            error_code=data.get("error_code"),
            error_message=data.get("error_message"),
            tokens=data.get("tokens", 0),
            tool_calls=data.get("tool_calls", 0),
            elapsed_ms=data.get("elapsed_ms", 0),
            attempts=data.get("attempts", 0),
            from_cache=data.get("from_cache", False),
            resumed=data.get("resumed", False),
            findings=data.get("findings", []),
        )


@dataclass
class TaskRun:
    """一次编排的完整结果。"""

    task_id: str
    results: list[SubtaskResult] = field(default_factory=list)
    status: Status = Status.OK
    total_tokens: int = 0
    total_tool_calls: int = 0
    wall_ms: int = 0
    degraded: bool = False

    def summary(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status.value,
            "degraded": self.degraded,
            "subtasks": [r.to_dict() for r in self.results],
            "total_tokens": self.total_tokens,
            "total_tool_calls": self.total_tool_calls,
            "wall_ms": self.wall_ms,
        }