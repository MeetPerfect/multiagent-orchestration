"""错误类型：区分可重试与不可重试，决定重试策略。"""

from __future__ import annotations


class OrchestrationError(Exception):
    """编排层错误基类。"""

    code = "ORCHESTRATION_ERROR"
    retryable = False

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


class RetryableError(OrchestrationError):
    """超时、5xx、限流等瞬时错误，应退避重试。"""

    code = "RETRYABLE"
    retryable = True


class FatalError(OrchestrationError):
    """参数错误、权限不足、校验失败，重试无意义，立即失败。"""

    code = "FATAL"


class BudgetExceeded(OrchestrationError):
    """任一预算触顶即终止，不再继续消耗。"""

    code = "BUDGET_EXCEEDED"


class SubtaskFailed(OrchestrationError):
    """必选子任务失败，整体任务失败。"""

    code = "SUBTASK_FAILED"