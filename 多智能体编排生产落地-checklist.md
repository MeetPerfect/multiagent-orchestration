# 多智能体编排生产落地 Checklist

> 面向后端开发/架构师；参数均为经验值并给区间，按压测结果调整。

## 1. 通信与协议

- **协议选型**：跨进程短链走 gRPC/HTTP，工具接入走 MCP，松耦合链路走 MQ，topic 按角色或任务划分。
- **同步扇出 vs 异步事件**：需聚合多子结果并同步返回用同步扇出（WaitGroup/barrier）；有依赖、可延后补齐用事件驱动，事件带 `task_id`、`parent_id`、`payload`。
- **超时与背压**：连接超时 100–500ms、整体超时 2–10s（经验值，按子任务分档）；信号量限流，队列积压超 1000–5000 条即拒绝新增、返降级态。

## 2. 任务编排与状态

- **编排边界**：含跨进程重试、人工介入、长等待、断点续跑的流程交 durable execution 引擎（如 Temporal）；纯内存一次性小流程可代码内 for 循环。
- **幂等键**：可重试操作生成 `{task_id}:{subtask_type}:{input_hash}` 落库，重复命中返上次结果；写操作在 DB 层加唯一索引兜底。
- **中断恢复**：状态持久化（输入快照、已完成步骤、当前节点），重启后按最近 checkpoint 续跑，已完成步骤不重放副作用。

## 3. 可靠性与预算

- **重试与退避**：超时/5xx/限流指数退避：initial 1s、系数 2.0、上限 30–100s、最多 3–5 次（经验值；Temporal 默认系数 2.0、上限 100×initial）；参数/权限/校验错误不重试。
- **去重**：入口请求带 `request_id`，24h 内同 request_id 复用结果；MQ 消费端按幂等键去重。
- **失败降级**：子任务预标可降级与否；可降级失败返部分结果加标记，不可降级失败整体失败并回滚副作用。
- **三级预算**：output token 2k–32k、墙钟 30s–5min、工具调用 5–20 次（均为经验值），任一触顶即终止并报预算超限错误。
- **并发配额**：全局在途任务、单 agent 并发、单用户/租户配额分别用信号量或计数器限流；单 agent 并发经验值 5–20。

## 4. 上下文与成本

- **上下文隔离**：子 agent 独立上下文，只注入所需结构化字段，不继承父对话；父 agent 不回填全量子对话。
- **回传摘要**：子 agent 只返 `status`、`summary`、产出物引用、错误码；全量 trace 与原文落对象存储，按需回查。
- **缓存**：同 prompt+工具入参结果缓存，TTL 10min–24h（经验值），键含模型版本与采样参数；嵌入结果单独建键。
- **模型分级**：规划/拆解/复核用贵模型，执行/抽取/分类/格式化用便宜模型；按任务类型配 model 路由表，禁止子任务自由选模型。

## 5. 可观测性与评测

- **Trace 贯穿**：子调用透传 W3C `traceparent`，子 agent 新建子 span 并继续下传；MQ 消息头携带 traceparent，消费端重建上下文。
- **Span 命名**：命名 `agent.{role}.{step}`（如 `agent.planner.plan`），attributes 带 `agent_role`、`task_id`、`model`、`token_usage`、`tool_name`；每次 LLM/工具调用各一 span。
- **关键指标**：分段时延（规划/检索/生成/工具调用）、单任务成本、子任务失败率、降级占比、结果冲突率。
- **离线回归集**：沉淀线上典型任务与故障样本（注入/超时/冲突），固定输入与期望；变更后批量回放，比对成功率、成本、时延。

## 6. 安全与权限

- **最小权限**：子 agent 凭证按任务签发、限 scope 与有效期；任务 A 的工具与数据不能被任务 B 复用。
- **工具白名单**：按角色配 allowed tools 清单，MCP 按清单过滤；写库/发消息/删除/下单单独标记。
- **人工确认**：高危操作（资金、对外发送、变更/删除）执行前挂起，审批通过后再调用，审批记录落审计日志。
- **注入面**：工具返回/文档/网页标记为不可信数据，与指令分栏；参数在代码层校验；模型输出进 HTML/SQL/shell 前按 sink 转义或参数化。

## 来源

- Temporal Retry Policy 默认值与退避系数：https://docs.temporal.io/encyclopedia/retry-policies
- Temporal Error Handling & Retry Patterns（NonRetryableErrorTypes、ScheduleToCloseTimeout）：https://docs.temporal.io/design-patterns/error-handling-patterns
- MCP Tools 规范（工具集可按授权范围返回）：https://modelcontextprotocol.io/specification/draft/server/tools
- OpenAI Agents SDK 静态工具过滤（allowed_tool_names）：https://openai.github.io/openai-agents-python/mcp/
- OpenTelemetry Context Propagation（W3C traceparent）：https://opentelemetry.io/docs/concepts/context-propagation/
- OWASP LLM Prompt Injection Prevention Cheat Sheet（不可信内容、权限校验、高危操作审批）：https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html
- Microsoft Learn：多 agent 分布式追踪（traceparent 跨 agent 传播）：https://learn.microsoft.com/en-us/training/modules/aaai-implement-distributed-observability-multi-agent-opentelemetry/2-design-distributed-trace-multi-agent-systems
