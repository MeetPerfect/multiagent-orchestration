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
) -> tuple[T, int]:
    """返回 (结果, 实际尝试次数)。

    非 OrchestrationError 的异常按不可重试处理，避免把编程错误当网络抖动重试。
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
            wait = delay
            if policy.jitter:
                wait = delay * (0.5 + random.random() * 0.5)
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