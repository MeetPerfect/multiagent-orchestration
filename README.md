<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/logo-dark.svg">
    <img src="./assets/logo.svg" alt="Estuary" width="300">
  </picture>
</p>

<p align="center"><strong>分片并行的 agent 编排，带可裁决的归并。</strong></p>

<p align="center">
  <a href="https://github.com/MeetPerfect/multiagent-orchestration/actions/workflows/ci.yml"><img src="https://github.com/MeetPerfect/multiagent-orchestration/actions/workflows/ci.yml/badge.svg" alt="ci"></a>
  <a href="#当前状态"><img src="https://img.shields.io/badge/tests-210%20passed-brightgreen.svg" alt="tests"></a>
  <a href="#快速开始"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="python"></a>
</p>

> 河口：多条支流各自奔流，最终汇入一处、由同一片水面裁决彼此的轻重。
> 扇出不是目的，把散落的结论收拢成一个能签字的结果才是。

多智能体编排的学习与落地仓库：先把拓扑、框架选型和生产规范写成文档，
再用一个**零第三方依赖**的 Python PoC 把最容易漏的工程问题写成可验证的代码，
最后在**真实仓库 + 真实模型**上跑出可对比的数据。

不做框架，只回答一个问题：**什么情况下多智能体真的比单 agent 划算，代价是什么。**

## 当前状态

| 项 | 状态 |
|---|---|
| 单测 | **541 个用例全绿**（Python 3.11 / 3.12 / 3.13 / 3.14 四档矩阵） |
| CI | 3.11/3.12/3.13/3.14 矩阵跑 unittest + 回归回放（回退即失败）+ golden 回放（离线）+ 跨进程 traceparent 验收；另有 lint（ruff，阻断）、覆盖率（只报告）、安装冒烟（含审批台 demo、质量抽检导出、Prometheus 指标断言）；同 ref 并发跑自动取消旧跑、每 job 设超时 |
| 真实模型 | 已接入（OpenAI 兼容中转，`gpt-5.6`），真实代码库跑通 |
| 真实验证 | SimCRUD（43 文件 / 3339 行）、xiaohongshu（463 文件 / 29244 行） |
| 进度 | 见 [任务进度清单](./任务进度清单.md) |

## 核心结论（都被数据支撑，不是观点）

**1. 编排收益 = 子任务独立 × 失败可恢复 × 结果可裁决。** 三者缺一，多智能体只是把延迟和 token 叠上去，质量不涨。

**2. 扇出的硬收益来自"墙钟 ≈ 最慢分支"和"上下文不累积"。** 真实代码库实测：

| 目标 | 规模 | 扇出 | 单 agent | 差异 |
|---|---|---|---|---|
| SimCRUD（Go） | 3 片 / 3339 行 | 14,259 token / 48.9 s | 23,432 token / 77.9 s | **token −39%，墙钟 −37%** |
| xiaohongshu（Java） | 12 片 / 29,244 行 | 255,370 token / 205.7 s（并发 3） | 估算约 1.6M token，实测不可行 | **串行累计 1174 s → 5.7× 提速** |

单 agent 贵在上下文串行累积：第 2、3 片的输入里带着前面全部代码。规模一大，"贵"就变成"跑不动"。

**3. 辩论/评审聚合的收益弱于宣传。** MoA 论文在 AlpacaEval 2.0 上 65.1% 超过 GPT-4o 的 57.5%，
但后续 Self-MoA 发现"同一个强模型多采样再聚合"反而更好 6.6%，说明多样性可能只是采样噪声。
所以"多 agent 辩论"不是默认选项，而是要 A/B 验证的假设。

## 功能清单

**执行与容错**：扇出-汇聚、异常收敛成 `SubtaskResult`（单分支不炸整池）、三级预算（token/墙钟/工具调用）、幂等键（含 role/model/prompt 版本）+ TTL（过期即删、按未命中处理）+ SQLite 主键、仅可重试错误的指数退避 + 服务端 `Retry-After` 优先 + 退避不越过剩余墙钟、run 级断点续跑、并发配额（拒绝不排队）、租户日预算账本。

**协作与安全**：工具白名单、按任务签发凭证（scope/有效期/撤销/跨任务）、高危操作审批闸门（fail-closed + 审计）、不可信工具输出包装（模型侧 tool call 已接，越权调用回填 `TOOL_NOT_ALLOWED` 而非抛穿）、模型输出进 HTML/CSV 的 sink 转义与公式注入中和。

**可观测与评测**：`agent.{role}.{step}` span（每 run 独立 trace，含 retry attempt span 与归并 span，属性带 model）、W3C traceparent 跨进程透传（队列 + 独立 worker 进程 + 重投/死信）、OTLP/HTTP 导出到真实 OTel Collector 并落盘校验、四指标看板（失败率/降级率/冲突率/成本 p50-p95）、16 例离线回归集（含结论冲突、空结果、超长输入、工具注入自检、凭证/审批/配额/续跑）+ 3 片真实输出 golden 回放、基线快照与回退阈值。

**归并**：置信度加权多数票（置信度钳制在 `[0,1]`，`NaN` 按 0 处理）、同一分支同一 key 只计一票、key 归一化（全半角/大小写/空白收敛）、平票标记未裁决、同文件 5 行容差聚类（相邻行不同措辞记为"互相印证"而非冲突）。

## 文档阅读顺序

1. [拓扑与协作范式](./多智能体编排-拓扑与协作范式.md) —— 四种拓扑的并发度、延迟、成本、失败模式
2. [框架横向对比](./多智能体编排框架横向对比.md) —— 6 框架 × 8 维度（版本按 PyPI/npm 元数据核对）
3. [生产落地 Checklist](./多智能体编排生产落地-checklist.md) —— 通信/状态/可靠性/成本/可观测/安全
4. [任务进度清单](./任务进度清单.md) —— 7 个阶段的完成度与下一步
5. [docs/adr/](./docs/adr/) —— 架构决策记录（0001 暂不引入 LangGraph / Temporal 及 2026-12-19 复核；0002 预算预占与账本事务边界）
6. [docs/RUNBOOK.md](./docs/RUNBOOK.md) —— 值班运维手册：故障码速查、账本/预占回收、checkpoint 清理、MQ 死信重放、审批审计、可观测出口

**为什么前三份方法论文档留在根目录、不进 `docs/`**：它们不是这个仓库的实现文档，而是"要不要做多智能体、用哪个框架"这个决策的输入材料——写代码之前先有这三份，ADR-0001 的结论就是从它们里推出来的。放在根目录是为了让人 clone 下来第一眼就能读到"为什么这么选"，而 `docs/` 只放**随实现演进、会过期**的东西（ADR、后续的设计说明）。一句话：根目录放常年不变的结论，`docs/` 放跟着代码一起改的记录。

## 快速开始

根目录一条命令（与 CI 同口径：ruff + 全量单测 + 回归回放）：

```bash
make check          # 等价于 make lint test replay；本机没装 ruff 时 make install 先装 dev 依赖
```

也可以逐条跑：

```bash
cd poc
python3 -m unittest discover -s tests -v          # 527 个用例，零依赖
PYTHONPATH=src python3 -m orchestra.cli --runs 2  # 跑两次，第二次全部命中缓存
PYTHONPATH=src python3 -m orchestra.replay        # 回归回放，回退则退出码 1
PYTHONPATH=src python3 -m orchestra.live_replay   # 真实输出 golden 回放，不联网
PYTHONPATH=src python3 examples/mq_demo.py --tasks 3   # 跨进程 traceparent 验收
```

也可以装成命令（`orchestra-demo` / `orchestra-replay`）：

```bash
pip install ./poc
orchestra-demo --runs 2        # 等价于 PYTHONPATH=src python3 -m orchestra.cli --runs 2
cd poc && orchestra-replay     # fixtures 路径相对 poc/，要在该目录下跑
```

接真实模型（任意 OpenAI 兼容端点）：

```bash
set -a && . ../.env && set +a
PYTHONPATH=src python3 examples/live_scan.py --repo ../targets/SimCRUD --shards 3 --dry-run
PYTHONPATH=src python3 examples/live_scan.py --repo ../targets/SimCRUD --shards 3
PYTHONPATH=src python3 -m orchestra.render_html --in reports/live-scan.json --out report.html
```

## 目录

```
├── 三份方法论文档 + 任务进度清单
├── docs/adr/                架构决策记录
├── docs/RUNBOOK.md          值班运维手册（故障码 / 清理 / 死信重放 / 审计 / 可观测）
└── poc/
    ├── src/orchestra/       编排层（orchestrator/merger/budget/idempotency/...）
    ├── tests/               527 个用例
    ├── fixtures/            回归集 + 真实模型 golden 录制
    └── examples/            live_run / live_scan / record_live / mq_demo / approval_demo
```

模块级说明见 [poc/README.md](./poc/README.md)。

## 踩过的坑（都在代码里修掉了）

| 坑 | 表现 | 修法 |
|---|---|---|
| 中转 WAF 拦默认 UA | `Python-urllib` 的请求必回 502，短请求偶尔能过，看起来像上游限流 | 显式设置 `User-Agent` |
| 中转软拦截页冒充成功 | HTTP 200 + "反蒸馏"声明 + 全零 usage，被当正常结果收下，静默污染结论 | 识别文案/零 usage，抛 `RELAY_BLOCKED` 走重试 |
| 行号偏移导致重复计数 | 同一处缺陷被两个分支在相邻行各报一次 | 同文件 5 行容差聚类，记 `agreements` |
| 越界置信度一票定胜负 | 模型输出 `confidence: 100` 直接压掉所有反对票 | 钳到 `[0,1]`，超出区间即视为"最强但只有一票" |
| 同一结论两种写法 | `Auth.java:30` 与 `auth.java:30` 各算一条，冲突检测形同虚设 | key 做 NFKC + 大小写 + 空白归一 |
| 缓存永不过期 | 缺陷已修复，旧结论被永远返回且无声 | TTL 到期即删，按未命中重算；不返回 stale |
| 换模型命中旧缓存 | 改了模型/prompt，同一输入仍拿到旧结论 | `model_id` / `prompt_version` 进幂等键 |
| 两次 run 共用一条 trace | Collector 侧看到"一个几小时长、内部穿插"的 trace，没法按 run 下钻 | 每次 run `begin_trace()` 开新 trace |
| 重试在 trace 里不可见 | "重试救回了多少"只能靠日志反推 | 失败尝试各发一条 `agent.{role}.attempt` span |
| 服务端说了等 30 秒，我们等 1 秒 | 按自己的曲线重试，窗口内必然再撞一次限流 | 有 `Retry-After` 就以它为准，不做抖动 |
| 墙钟只剩 5 秒，单次调用照等 60 秒 | 预算拦得住 token，拦不住时间 | 客户端 timeout 取 `min(默认, 剩余墙钟)`；退避若超出剩余预算直接失败 |
| 模型拿到工具后一直越权重试 | 拒绝被当成异常抛出，模型看不到"你不能调" | 越权调用回填 `<tool_error code="TOOL_NOT_ALLOWED">` 让模型收手 |
| 工具调用和 token 记两本账 | 工具次数不受这条链预算约束 | `LLMAgent` 把子任务 Budget 注入 toolbox，两者同账 |
| 单 agent 基线在规模上不可行 | 12 片累计上下文推到百万 token 级 | `--no-single`，把规模上限本身当成结论 |
| 重投丢 traceparent | 重试后的 span 各自成新 trace，排障对不上号 | `nack(requeue=True)` 不动 headers |
| 两个并发 run 同时判"还有额度" | check 与 charge 之间有一整个 run 的窗口，两个都放行、跑完记两倍账 | 入口原子预占 `reserve_ratio`，结束 `settle` 退差额、异常 `release` |
| 多进程共用 ledger.db 预占可能重复 | 依赖 sqlite3 隐式事务的副作用——上一句是读还是写决定有没有事务 | autocommit + 显式 `BEGIN IMMEDIATE`，`读剩余 → 预占` 整段持写锁 |
| 审批台按钮点了没反应 | `onclick="decide({json.dumps(id)}, true)"` 里 JSON 自带双引号把属性截断 | HTML 属性转义（`html.escape(..., quote=True)`） |
| 幂等库过期条目清不掉 | 惰性删只覆盖又被访问到的 key，过期后再不被查的结论永久占表 | `purge_expired()` 批量清理 |
| 抽检拿不到真实扫描的 findings | 录音是 `response` 内嵌 JSON 字符串，live_scan 报告是 `fanout.results[].findings` | `load_report()` + `--report` |

## 参与讨论

- 改进建议走 [Issues](https://github.com/MeetPerfect/multiagent-orchestration/issues)，每条带背景、建议与验收标准
- 没拍板的设计问题走 [Discussions](https://github.com/MeetPerfect/multiagent-orchestration/discussions)，结论沉淀成 ADR 或 Issue

## CI 约定

- lint 为阻断项：`ruff check .`（在 `poc/` 下）必须全绿才能合并；确需兜底捕获任意异常处用带理由的 `# noqa: BLE001` 逐行豁免，不全局关规则。
- ruff 版本唯一事实来源是 `poc/pyproject.toml` 的 `[tool.ruff] required-version`，CI 与 `dev` extra 都钉同一版本（当前 `0.17.8`）。本地请用它装：
  ```bash
  pip install -e "./poc[dev]"    # 装到 0.17.8
  cd poc && ruff check .
  ```
  用别的版本跑 `ruff check` 会直接报版本不符并要求换版本，而不是给你一套和 CI 不同的结论。升级 ruff 是一次独立改动：同时改 `required-version`、`dev` extra、CI 的 `pip install ruff==<版本>`，并在 PR 里贴出这次升级新增/消失的告警。
- GitHub Actions 一律固定到 commit SHA 并在行尾注释对应版本（如 `actions/checkout@<sha> # v4`），不直接引用可被上游移动的 tag；升级时改 SHA 与注释，并在 PR 里说明新旧版本。
- `concurrency: ci-${{ github.ref }}` + `cancel-in-progress: true`：同一 ref 新推一次就取消旧跑，避免排队烧 runner；每个 job 设 `timeout-minutes`，卡死不会占满 6 小时上限。
- smoke job 额外断言 `orchestra-demo --prometheus` 的输出含 `orchestra_runs_total 1` 与 `# TYPE orchestra_tokens_total counter`，保证指标出口在安装态可用。
