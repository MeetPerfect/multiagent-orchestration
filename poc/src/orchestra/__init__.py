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
from .approval_desk import ApprovalDesk, ApprovalDeskServer, load_audit
from .approval_webhook import WebhookApprovalGate
from .budget import Budget, BudgetLimits
from .checkpoint import NullCheckpointStore, RunState, SqliteCheckpointStore
from .credentials import Credential, CredentialBroker, CredentialError
from .dispatch import DispatchConfig, DispatchReport, MQDispatcher
from .errors import (
    BudgetExceeded,
    FatalError,
    OrchestrationError,
    RetryableError,
    SubtaskFailed,
)
from .idempotency import NullResultStore, SqliteResultStore
from .ledger import LedgerConfig, Reservation, TokenLedger, ledger_from_env
from .merger import Conflict, MergedReport, merge_results
from .models import (
    Status,
    Subtask,
    SubtaskKind,
    SubtaskResult,
    TaskRun,
)
from .mq import Message, SQLiteQueue
from .orchestrator import Orchestrator, OrchestratorConfig
from .otel import build_payload, export_otlp, to_otlp_span
from .quality import (
    Finding,
    export_label_sheet,
    load_recordings,
    load_report,
    render_report,
    sample,
    score,
)
from .quota import QuotaConfig, QuotaExceeded, QuotaManager
from .report import Dashboard, aggregate, render, to_prometheus
from .retry import RetryPolicy, backoff_schedule, call_with_retry
from .sinks import UnsafeSinkError, query, run_command, sql_ident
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
    "ApprovalDesk",
    "ApprovalDeskServer",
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
    "Dashboard",
    "Decision",
    "DenyAll",
    "DispatchConfig",
    "DispatchReport",
    "FakeAgent",
    "FatalError",
    "Finding",
    "FunctionTool",
    "LedgerConfig",
    "MQDispatcher",
    "MergedReport",
    "Message",
    "NullCheckpointStore",
    "NullResultStore",
    "OrchestrationError",
    "Orchestrator",
    "OrchestratorConfig",
    "QuotaConfig",
    "QuotaExceeded",
    "QuotaManager",
    "RecordingGate",
    "Reservation",
    "RetryPolicy",
    "RetryableError",
    "RunState",
    "SQLiteQueue",
    "SpanCollector",
    "SqliteCheckpointStore",
    "SqliteResultStore",
    "Status",
    "Subtask",
    "SubtaskFailed",
    "SubtaskKind",
    "SubtaskResult",
    "TaskRun",
    "TokenLedger",
    "Tool",
    "ToolBox",
    "ToolNotAllowed",
    "ToolNotFound",
    "ToolPolicy",
    "ToolResult",
    "ToolSpec",
    "UnsafeSinkError",
    "WebhookApprovalGate",
    "aggregate",
    "backoff_schedule",
    "build_payload",
    "call_with_retry",
    "export_label_sheet",
    "export_otlp",
    "ledger_from_env",
    "load_audit",
    "load_recordings",
    "load_report",
    "merge_results",
    "query",
    "render",
    "render_report",
    "request_approval",
    "run_command",
    "sample",
    "score",
    "sql_ident",
    "to_otlp_span",
    "to_prometheus",
    "traceparent",
]

__version__ = "0.1.0"