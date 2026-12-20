"""演示：审批请求走 HTTP 到本地审批台，审批人点了才算数。

    python examples/approval_demo.py --auto     # 后台自动批准一次，演示整条链路
    python examples/approval_demo.py            # 起审批台，等你在浏览器里点「批准」

启动后会打印审批台地址（http://127.0.0.1:<port>/）：浏览器打开能看到这张单子的
摘要、task/subtask、角色，点「批准」或「拒绝」。不点就等到超时——按 fail-closed
处理为拒绝，子任务不会执行。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time

from orchestra.agents import FakeAgent
from orchestra.approval import RecordingGate
from orchestra.approval_desk import ApprovalDesk, ApprovalDeskServer
from orchestra.approval_webhook import WebhookApprovalGate
from orchestra.budget import BudgetLimits
from orchestra.idempotency import NullResultStore
from orchestra.models import Status, Subtask, SubtaskKind
from orchestra.orchestrator import Orchestrator, OrchestratorConfig


def subtask() -> Subtask:
    return Subtask(
        id="write-prod",
        kind=SubtaskKind.DRAFT,
        input="把 user 表里 is_deleted=1 的记录归档到冷表",
        role="worker",
        requires_approval=True,
    )


def auto_approver(desk: ApprovalDesk) -> None:
    """演示用：等工单一出现就批准。真实场景是在浏览器点 / IM 里回。"""

    def worker() -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            pend = desk.pending()
            if pend:
                time.sleep(0.1)
                desk.decide(pend[0].id, approved=True, operator="demo-bot", reason="演示自动批准")
                return
            time.sleep(0.02)

    threading.Thread(target=worker, daemon=True).start()


async def main() -> int:
    parser = argparse.ArgumentParser(description="审批闸门走 HTTP 审批台")
    parser.add_argument("--port", type=int, default=8765, help="审批台监听端口")
    parser.add_argument("--auto", action="store_true", help="后台自动批准（仅演示）")
    parser.add_argument("--timeout", type=float, default=60.0, help="等待审批人决定的秒数")
    parser.add_argument("--audit", default="", help="审计 JSONL 落盘路径（默认不落盘）")
    parser.add_argument("--restore", action="store_true", help="启动时从 --audit 回放恢复未决/已决工单")
    args = parser.parse_args()

    desk = ApprovalDesk(audit_path=args.audit or None, restore=args.restore)
    server = ApprovalDeskServer(desk, port=args.port)
    server.start()
    print(f"审批台: http://127.0.0.1:{server.port}/   （待审批单会出现在这里）")
    if args.auto:
        auto_approver(desk)

    gate = RecordingGate(
        WebhookApprovalGate(server.approval_url, mode="poll", poll_interval_s=0.1, timeout_s=5)
    )
    orch = Orchestrator(
        {"worker": FakeAgent(role="worker", tokens=120, latency_s=0.05)},
        NullResultStore(),
        OrchestratorConfig(
            limits=BudgetLimits(tokens=2_000, seconds=5.0),
            approval_timeout_s=args.timeout,
        ),
        gate=gate,
    )

    try:
        run = await orch.run("demo-approval", [subtask()])
    finally:
        server.stop()

    result = run.results[0]
    print(f"\n任务状态: {run.status.value}  子任务: {result.status.value}  {result.error_code or ''}")
    for req, decision in gate.records:
        print(
            f"审批记录: subtask={req.subtask_id} approved={decision.approved} "
            f"operator={decision.operator} reason={decision.reason}"
        )
    # 未获批准（拒绝/超时）退出码非零——CI 冒烟与脚本里能当判据用
    return 0 if result.status == Status.OK else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))