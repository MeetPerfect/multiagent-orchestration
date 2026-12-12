# poc —— 多智能体编排最小骨架

零第三方依赖，Python 3.11+ 直接跑。目标不是做框架，而是把落地 checklist 里
最容易漏的四件事先写成可验证的代码：**幂等、三级预算、可重试退避、失败降级**。

## 快速开始

```bash
cd poc
PYTHONPATH=src python3 -m orchestra.cli --runs 2          # 跑两次，第二次应全部命中缓存
PYTHONPATH=src python3 -m orchestra.cli --db ./run.db    # 幂等库落盘，跨进程也生效
python3 -m unittest discover -s tests -v                 # 23 个用例
```

预期：第一次 `total_tokens=1520`、`wall_ms≈151`；第二次 `total_tokens=0`，全部 `from_cache=true`。

## 目录

```
src/orchestra/
  orchestrator.py  扇出-汇聚编排，异常收敛成 SubtaskResult，不让单分支炸掉整池
  budget.py        三级预算：output token / 墙钟 / 工具调用次数
  idempotency.py   幂等键 {task_id}:{subtask_type}:{input_hash} + SQLite 主键去重
  retry.py         仅可重试错误退避（Temporal 默认：系数 2.0、上限 100×initial）
  agents.py        子 agent 协议 + 可注入故障的 FakeAgent
  tracing.py       agent.{role}.{step} span、W3C traceparent、可选 OTel 桥接
tests/             23 个用例，覆盖下面四条判据
```

## 已通过的判据

| 判据 | 用例 |
|---|---|
| 同输入重跑 10 次结果一致，agent 只被调用一次 | `test_repeat_10_times_same_result_no_side_effects` |
| 缓存命中不再计费 | `test_cache_hit_marks_from_cache` |
| 单分支挂死不影响其他分支，挂死标 TIMEOUT | `test_hanging_branch_isolated` |
| 必选失败整体失败 / 可选失败降级 | `test_required_failure_fails_whole_task` / `test_optional_failure_degrades` |
| 参数类错误不重试，瞬时错误按 1s→2s→4s 退避 | `test_fatal_not_retried` / `test_backoff_schedule_matches_temporal_defaults` |
| 扇出墙钟 ≈ 最慢分支，不是求和 | `test_fanout_wall_time_is_slowest_not_sum` |

## 设计取舍

- **异常不外抛**：`_run_one` 把子任务异常全部收敛成 `SubtaskResult`，避免 `TaskGroup`
  在一个分支失败时 cancel 掉兄弟分支。整体成败放到归并阶段按 `required` 判定。
- **预算是单任务级**：每个子任务一份 `Budget`，不是全局一份。全局预算下，一个贵分支
  就能吃掉别人的额度。
- **缓存不计费**：命中缓存的结果仍保留原 token 数用于排查，但 `TaskRun.total_tokens`
  排除它们，成本统计不重复计。
- **假 agent 先跑通**：编排逻辑与模型解耦，接入真实 LLM 只改 `agents.py` 的实现，
  编排层零改动。

## 未做（下一步）

- 真实模型接入 + token 从 usage 回填
- 单 agent 基线对比、离线回归集回放
- 结果冲突裁决（多分支结论不一致时的仲裁策略）
- OTel Collector 实际导出与看板