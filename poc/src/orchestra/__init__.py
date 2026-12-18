"""orchestra —— 多智能体编排的最小可运行骨架。

只做扇出-汇聚一种拓扑，先把手写编排的四件事跑通：
幂等、三级预算、可重试退避、失败降级。
"""

from .agents import Agent, AgentOutput, FakeAgent
from .approval import (
    ApprovalDenied,
    ApprovalGate,
    ApprovalRequest,
    AutoApprove,
    Decision,
    DenyAll,
    RecordingGate,
    request_approval,
)
from .budget import Budget, BudgetLimits
from .checkpoint import NullCheckpointStore, RunState, SqliteCheckpointStore
from .credentials import Credential, CredentialBroker, CredentialError
from .errors import (
    BudgetExceeded,
    FatalError,
    OrchestrationError,
    RetryableError,
    SubtaskFailed,
)
from .idempotency import NullResultStore, SqliteResultStore
from .merger import Conflict, MergedReport, merge_results
from .models import (
    Status,
    Subtask,
    SubtaskKind,
    SubtaskResult,
    TaskRun,
)
from .orchestrator import Orchestrator, OrchestratorConfig
from .quota import QuotaConfig, QuotaExceeded, QuotaManager
from .retry import RetryPolicy, backoff_schedule, call_with_retry
from .tools import (
    FunctionTool,
    Tool,
    ToolBox,
    ToolNotAllowed,
    ToolNotFound,
    ToolPolicy,
    ToolResult,
    ToolSpec,
)
from .tracing import SpanCollector, traceparent

__all__ = [
    "Agent",
    "AgentOutput",
    "ApprovalDenied",
    "ApprovalGate",
    "ApprovalRequest",
    "AutoApprove",
    "Budget",
    "BudgetExceeded",
    "BudgetLimits",
    "Conflict",
    "Credential",
    "CredentialBroker",
    "CredentialError",
    "Decision",
    "DenyAll",
    "FakeAgent",
    "FatalError",
    "FunctionTool",
    "MergedReport",
    "NullCheckpointStore",
    "NullResultStore",
    "OrchestrationError",
    "Orchestrator",
    "OrchestratorConfig",
    "QuotaConfig",
    "QuotaExceeded",
    "QuotaManager",
    "RecordingGate",
    "RetryPolicy",
    "RetryableError",
    "RunState",
    "SpanCollector",
    "SqliteCheckpointStore",
    "SqliteResultStore",
    "Status",
    "Subtask",
    "SubtaskFailed",
    "SubtaskKind",
    "SubtaskResult",
    "TaskRun",
    "Tool",
    "ToolBox",
    "ToolNotAllowed",
    "ToolNotFound",
    "ToolPolicy",
    "ToolResult",
    "ToolSpec",
    "backoff_schedule",
    "call_with_retry",
    "merge_results",
    "request_approval",
    "traceparent",
]

__version__ = "0.1.0"