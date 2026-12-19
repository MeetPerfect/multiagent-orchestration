"""重试：只对可重试错误退避，参数/权限/校验错误立刻失败。

退避参数对齐 Temporal 默认：系数 2.0，上限默认 100×initial。
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from .errors import OrchestrationError, RetryableError

T = TypeVar("T")


@dataclass
class RetryPolicy:
    max_attempts: int = 4
    initial_s: float = 1.0
    factor: float = 2.0
    cap_s: float = 30.0
    jitter: bool = True


async def call_with_retry(
    fn: Callable[[], Awaitable[T]],
    policy: RetryPolicy | None = None,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    on_attempt: Callable[[int, Exception], None] | None = None,
    remaining_s: Callable[[], float] | None = None,
) -> tuple[T, int]:
    """返回 (结果, 实际尝试次数)。

    非 OrchestrationError 的异常按不可重试处理，避免把编程错误当网络抖动重试。

    remaining_s 给的是"这条链还剩多少墙钟"：如果按退避/Retry-After 要等的时间
    已经超过剩余预算，就别等了——等完也必然超时，早失败还能把时间让给别的分支。
    """
    policy = policy or RetryPolicy()
    delay = policy.initial_s
    last_exc: Exception | None = None

    for attempt in range(1, policy.max_attempts + 1):
        try:
            return await fn(), attempt
        except OrchestrationError as exc:
            last_exc = exc
            if on_attempt:
                on_attempt(attempt, exc)
            if not exc.retryable or attempt >= policy.max_attempts:
                raise
            server_wait = getattr(exc, "retry_after_s", None)
            if server_wait is not None:
                # 服务端给了明确等待时长就以它为准，不做抖动也不用我方曲线覆盖，
                # 但仍受上面的 max_attempts 约束
                wait = max(0.0, float(server_wait))
            else:
                wait = delay
                if policy.jitter:
                    wait = delay * (0.5 + random.random() * 0.5)
            if remaining_s is not None and wait >= remaining_s():
                # 等到头也没有预算了：直接失败，别把墙钟耗在一次注定超时的等待上
                raise
            await sleep(wait)
            delay = min(delay * policy.factor, policy.cap_s)

    raise last_exc if last_exc else RetryableError("retry exhausted")


def backoff_schedule(policy: RetryPolicy) -> list[float]:
    """给测试与文档用的理论退避序列（不含抖动）。"""
    seq: list[float] = []
    delay = policy.initial_s
    for _ in range(policy.max_attempts - 1):
        seq.append(round(delay, 3))
        delay = min(delay * policy.factor, policy.cap_s)
    return seq