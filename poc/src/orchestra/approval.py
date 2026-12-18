"""审批闸门：高危子任务执行前必须有人放行。

设计原则是 **fail-closed**：没配闸门、闸门抛异常、审批超时，一律视为拒绝。
"忘了配审批"不应该变成"高危操作直接执行"。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Protocol

from .errors import OrchestrationError
from .models import Subtask


class ApprovalDenied(OrchestrationError):
    code = "APPROVAL_DENIED"


@dataclass(frozen=True)
class ApprovalRequest:
    task_id: str
    subtask_id: str
    kind: str
    role: str
    summary: str

    def to_dict(self) -> dict[str, str]:
        return {
            "task_id": self.task_id,
            "subtask_id": self.subtask_id,
            "kind": self.kind,
            "role": self.role,
            "summary": self.summary,
        }


@dataclass
class Decision:
    approved: bool
    reason: str = ""
    operator: str = "unknown"
    decided_at: float = field(default_factory=time.time)


class ApprovalGate(Protocol):
    async def request(self, req: ApprovalRequest) -> Decision: ...


class AutoApprove:
    """仅用于测试与本地联调，生产禁止默认使用。"""

    async def request(self, req: ApprovalRequest) -> Decision:
        return Decision(True, "auto", "auto-approve")


class DenyAll:
    async def request(self, req: ApprovalRequest) -> Decision:
        return Decision(False, "默认拒绝", "deny-all")


class RecordingGate:
    """包一层记录所有审批，便于落审计日志。"""

    def __init__(self, inner: ApprovalGate | None = None) -> None:
        self._inner = inner
        self.records: list[tuple[ApprovalRequest, Decision]] = []

    async def request(self, req: ApprovalRequest) -> Decision:
        if self._inner is None:
            decision = Decision(False, "未配置审批人", "fail-closed")
        else:
            try:
                decision = await self._inner.request(req)
            except Exception as exc:  # noqa: BLE001 闸门自身故障也按拒绝处理，须兜住任意异常
                decision = Decision(False, f"审批异常: {exc!r}", "fail-closed")
        self.records.append((req, decision))
        return decision


async def request_approval(
    gate: ApprovalGate | None, req: ApprovalRequest, timeout_s: float = 300.0
) -> Decision:
    if gate is None:
        return Decision(False, "未配置审批闸门", "fail-closed")
    try:
        return await asyncio.wait_for(gate.request(req), timeout=timeout_s)
    except TimeoutError:
        return Decision(False, f"审批超时 {timeout_s}s", "fail-closed")
    except Exception as exc:  # noqa: BLE001 审批通道任意异常都 fail-closed 按拒绝处理
        return Decision(False, f"审批异常: {exc!r}", "fail-closed")


def build_request(task_id: str, subtask: Subtask) -> ApprovalRequest:
    return ApprovalRequest(
        task_id=task_id,
        subtask_id=subtask.id,
        kind=subtask.kind.value,
        role=subtask.role,
        summary=f"{subtask.kind.value}: {subtask.input[:120]}",
    )