"""并发配额：在途任务数、单任务子任务数、租户隔离。

策略是 **拒绝而不是排队**：队列堆积在多 agent 系统里比报错更危险——
上游以为任务在跑，实际排在五千条后面，最后集体超时，排障时看不出根因。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import AsyncIterator

from .errors import OrchestrationError


class QuotaExceeded(OrchestrationError):
    code = "QUOTA_EXCEEDED"


@dataclass
class QuotaConfig:
    max_inflight_per_tenant: int = 4
    max_subtasks_per_task: int = 32
    max_tenants: int = 200


class QuotaManager:
    def __init__(self, config: QuotaConfig | None = None) -> None:
        self.config = config or QuotaConfig()
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._inflight: dict[str, int] = {}

    def _sem(self, tenant: str) -> asyncio.Semaphore:
        sem = self._sems.get(tenant)
        if sem is None:
            if len(self._sems) >= self.config.max_tenants:
                raise QuotaExceeded(
                    f"租户数超过上限 {self.config.max_tenants}", code="QUOTA_TENANTS"
                )
            sem = asyncio.Semaphore(self.config.max_inflight_per_tenant)
            self._sems[tenant] = sem
            self._inflight[tenant] = 0
        return sem

    def check_subtask_count(self, n: int) -> None:
        if n > self.config.max_subtasks_per_task:
            raise QuotaExceeded(
                f"子任务数 {n} 超过单任务上限 {self.config.max_subtasks_per_task}",
                code="QUOTA_SUBTASKS",
            )

    @asynccontextmanager
    async def slot(self, tenant: str, *, wait: bool = False, timeout_s: float | None = None) -> AsyncIterator[None]:
        """占一个在途名额。

        wait=False（默认）时名额已满立即抛 QuotaExceeded，不排队；
        需要排队时显式传 wait=True 并给 timeout，避免无限等待。
        """
        sem = self._sem(tenant)
        if not wait and sem.locked():
            raise QuotaExceeded(
                f"租户 {tenant} 在途任务已满 {self.config.max_inflight_per_tenant}",
                code="QUOTA_INFLIGHT",
            )
        try:
            if wait:
                await asyncio.wait_for(sem.acquire(), timeout=timeout_s)
            else:
                await sem.acquire()
        except asyncio.TimeoutError as exc:
            raise QuotaExceeded(
                f"租户 {tenant} 等待名额超时 {timeout_s}s", code="QUOTA_TIMEOUT"
            ) from exc

        self._inflight[tenant] += 1
        try:
            yield
        finally:
            self._inflight[tenant] -= 1
            sem.release()

    def inflight(self, tenant: str) -> int:
        return self._inflight.get(tenant, 0)

    def tenants(self) -> list[str]:
        return sorted(self._sems)