# Estuary · 值班运维手册（Runbook）

> 适用于 `poc/` 下的代码。命令默认在 **`poc/` 目录**下执行（`PYTHONPATH=src python3 …`）。
> 所有命令都在本仓库 618 个用例对应的 main 上验证过，可直接复制。

## 0. 一键体检

仓库根目录：`make check`（= lint + test + replay，与 CI 同口径；没装 ruff 先 `make install`）。

```bash
cd poc
PYTHONPATH=src python3 -m unittest discover -s tests        # 全量单测
PYTHONPATH=src python3 -m orchestra.replay                 # 回归回放，回退直接退出码 1
PYTHONPATH=src python3 -m orchestra.cli --runs 1 --prometheus   # 端到端 + Prometheus 文本
PYTHONPATH=src python3 examples/mq_demo.py --tasks 3 --work-s 0.1   # 跨进程 traceparent 验收
```

## 1. 故障码速查

| 错误码 | 含义 | 首发位置 | 处置 |
|---|---|---|---|
| `BUDGET_TOKENS` | 子任务 / run 的 token 预算耗尽 | `budget.py`、`llm.py` | 调大 `BudgetLimits.tokens` 或拆小任务 |
| `BUDGET_WALL_TIME` | 墙钟预算耗尽 | `budget.py`、`orchestrator.py` | 调大 `seconds`。注意墙钟超时是"立即返回、请求仍在后台跑"，不是真取消 |
| `BUDGET_TOOL_CALLS` | 工具调用次数超限 | `budget.py` | 调大 `tool_calls` |
| `BUDGET_EXCEEDED` | 预算异常基类 | `errors.py` | 看具体子类 code |
| `DAILY_TOKEN_CAP` | 日账本额度不足 / 预占被拒 | `ledger.py` | 看 §2 账本快照；确认是否被过期预占占住 |
| `QUOTA_INFLIGHT` / `QUOTA_SUBTASKS` / `QUOTA_TENANTS` / `QUOTA_TIMEOUT` / `QUOTA_EXCEEDED` | 并发配额 | `quota.py` | 调大 `QuotaConfig`、降并发，或等待在途任务释放 |
| `APPROVAL_DENIED` | 审批被拒 / 超时 / 回调异常（一律 fail-closed） | `approval.py`、`orchestrator.py` | 看 §5 审批台与审计 |
| `TOOL_NOT_ALLOWED` / `TOOL_NOT_FOUND` / `TOOL_FAILED` | 工具白名单拦截 / 未注册 / 执行失败 | `tools.py` | 查 `ToolPolicy` 白名单与工具注册名 |
| `UPSTREAM_TIMEOUT` | 模型上游超时 | `llm.py` | 查网络、中转与客户端 timeout 设置 |
| `RELAY_BLOCKED` | 中转返回"反蒸馏拦截"（HTTP 200 但 usage 全 0） | `llm.py` | 该中转/模型不可用；换线路，别重试空烧 |
| `WORKER_ERROR` | MQ worker 回传 `ok=false` 且未带 error_code | `dispatch.py` | 看 worker 输出里的 `payload.fail_with` 与死信 |

## 2. 账本与预占（DAILY_TOKEN_CAP）

环境变量入口（`ledger_from_env()` 统一读）：

| 变量 | 含义 | 默认 |
|---|---|---|
| `ORCHESTRA_DAILY_TOKEN_CAP` | 日 token 上限；不设则账本不启用 | 未设 |
| `ORCHESTRA_RESERVE_RATIO` | 单次 run 预占比例（0–1） | `0` |
| `ORCHESTRA_RESERVATION_LEASE_S` | 预占租约秒数，超时未结算会被回收 | `3600` |

```python
from orchestra import LedgerConfig, TokenLedger

l = TokenLedger("ledger.db", LedgerConfig(daily_tokens=2_000_000, reserve_ratio=0.25))
print(l.snapshot("default"))        # used / reserved / limit / remaining / available
print("本次回收过期预占:", l.reclaim_expired())
```

- 进程被 `kill -9` 后 `reserved` 可能留在账上：等租约到期后，下一次 `reserve()` 会自动回收；
  也可直接调 `reclaim_expired()`。
- 旧库打开时会自动 `ALTER TABLE` 补 `reserved` 列，不用手工迁移。
- 多进程共用同一个 `ledger.db` 时写操作走 `BEGIN IMMEDIATE`，串行化不会双倍击穿。

## 3. 幂等库与 checkpoint 清理

```python
from orchestra import SqliteCheckpointStore, SqliteResultStore

SqliteResultStore("idem.db", ttl_s=7 * 86400).purge_expired()   # 没设 ttl_s 时返回 0
SqliteCheckpointStore("state.db").purge_stale(7 * 86400)        # max_age_s 必填且必须 > 0
```

- 幂等库 TTL 的惰性删除只覆盖"又被查到的 key"；长期不再访问的要用 `purge_expired()` 批量扫。
- checkpoint 表按 `updated_at` 清理；边界相等（`== cutoff`）保留。

## 4. MQ 死信：查看 / 重放 / 清理

```bash
# 只读查看：列出后直接退出、不消费任何消息（不受 --max 影响）
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --list-dead
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --list-dead --dead-limit 20 --dead-offset 20
# 只读队列快照：ready / inflight / dead（缺失状态补 0），不消费
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --stats
# 只做运维动作、不消费（--max 0）
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --max 0 --redrive-dead
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --max 0 --purge-dead
# 只删指定 id 的死信（逗号分隔正整数）
PYTHONPATH=src python3 -m orchestra.worker --queue q.db --topic scan --spans spans.jsonl --max 0 --purge-dead-ids 3,4
```

```python
from orchestra import SQLiteQueue

q = SQLiteQueue("q.db")
print(q.stats("scan"))          # {"ready": n, "inflight": n, "dead": n}
print(q.dead_letters("scan"))   # 死信（headers 里的 traceparent 原样保留）
q.close()
```

- `redrive` 会把死信置回 `ready`、`attempts` 归零、`visible_at=0`，**headers（含 traceparent）不变**，
  重放后的重试仍挂在同一条链路上。
- 输出为一行 JSON：`{"action": "redrive-dead", "topic": "scan", "count": n}`。
- `--list-dead` 每条死信输出一行 `{"action": "dead-letter", "id", "topic", "attempts", "traceparent", "payload"}`，末尾一行 `{"action": "list-dead", "topic", "count", "offset", "limit"}`；`--dead-limit` 默认 50、`0` 为不限，`--dead-offset` 跳过最前 N 条（都按 id 升序、负数报参数错退出码 2）。
- `--list-dead` 是纯只读模式：列出后进程直接退出、不消费消息（即使 `--max` 为默认 1 或更大）；与 `--redrive-dead` / `--purge-dead` 同用，或 `--redrive-dead` 与 `--purge-dead` 同用，均参数错退出码 2 且不改队列。
- `--stats` 只读打印队列快照一行 `{"action": "stats", "topic", "ready", "inflight", "dead"}`（零值键也补齐）后直接退出、不消费；不能与 `--list-dead` / `--redrive-dead` / `--purge-dead` 同用（退出码 2）。
- `--purge-dead-ids 3,4` 只删指定 id 中仍是死信的消息，输出 `{"action": "purge-dead", "topic", "count", "ids"}`；未知/已不是死信的 id 忽略并计入 `count=0`，格式不是逗号分隔正整数或与 `--list-dead` / `--redrive-dead` / `--purge-dead` / `--stats` 同用退出码 2 且不改队列。
- 长任务防重投：`orchestra.worker --visibility-s 30` 会在处理期间起 `VisibilityHeartbeat` 后台按 1/3 可见期自动续租（返回 False = 消息已不是你的，自动停手）；手工场景也可直接 `q.extend_visibility(msg.id, 30.0, expected_attempts=msg.attempts)`。
- 优雅停机：向 worker 进程发 `SIGTERM`（Ctrl-C 之外的容器/系统 kill 默认信号）时，worker 不立即退出，而是把手头这条消息处理完、ack 或按退避 requeue 后退出，输出 `{"action": "stopped", "handled": n}` 且退出码 0；其余 ready 消息留在队列里给下一个 worker。

## 5. 审批台与审计

```bash
PYTHONPATH=src python3 examples/approval_demo.py --port 8765 --audit approvals.jsonl --auto
# 浏览器打开 http://127.0.0.1:8765/ ；去掉 --auto 即人工点「批准 / 拒绝」
```

- Prometheus 抓取：`GET /metrics`（与 `/api/` 同一 Bearer 鉴权，未配置 token 时开放）返回 `text/plain; version=0.0.4`，内容为 `approval_tickets{status="pending|approved|denied"} <n>` 三条 gauge，可直接写进 scrape config。
- 审计文件是 append-only JSONL：`created` / `decided` / `decide_ignored`。
- HTTP 查看（如启了 `token`，与 `/api/` 一样带 `Authorization: Bearer <token>`）：
  `GET /api/audit` → `{"events": [...]}`（可加 `?event=decided&ticket_id=<id>&limit=50` 过滤，`limit` 取最近 N 条）；审计文件损坏时回 500 `audit log corrupted`。
- 代码读回：`from orchestra import load_audit; load_audit("approvals.jsonl")`（坏行抛 `ValueError` 带行号）。
- **fail-closed**：审计写失败会抛 `OSError`，工单保持 `pending`——先修磁盘/权限再批。
- 重启恢复：`ApprovalDesk(audit_path=..., restore=True)`（或 `approval_demo.py --audit <path> --restore`）从审计 JSONL 回放工单表；审计损坏抛 `ValueError` 不半恢复。

## 6. 可观测性

| 出口 | 命令 / 接口 |
|---|---|
| Prometheus 文本 | `orchestra.cli --runs 1 --prometheus`，或 `to_prometheus(aggregate(runs))` |
| OTLP 导出 | `orchestra.cli --otel-endpoint http://127.0.0.1:4318 --runs 1` |
| span 落盘 | `--trace-out spans.jsonl`（JSONL） |
| 跨进程 traceparent | `examples/mq_demo.py --tasks 3 --work-s 0.1`（同 CI） |
| 回放结果 JSON | `orchestra.replay --json-out out.json`（`ok` / `baseline_found` / `problems` / `variants`，适合 CI 归档） |
| 真实模型调用 | `examples/live_scan.py`（`.env` 里的 `OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL`；`RELAY_BLOCKED` 说明中转被反蒸馏拦截） |

## 7. 环境变量速查

| 变量 | 用途 |
|---|---|
| `ORCHESTRA_DAILY_TOKEN_CAP` | 日 token 上限（不设 = 不启用账本） |
| `ORCHESTRA_RESERVE_RATIO` | 单次 run 预占比例 |
| `ORCHESTRA_RESERVATION_LEASE_S` | 预占租约秒数 |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_MODEL` | 真实模型线路（写 `poc/.env`，已在 `.gitignore`，权限 600） |