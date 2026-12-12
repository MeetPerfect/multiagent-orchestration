# multiagent-orchestration

多智能体编排的学习与落地仓库：先把拓扑、框架选型和生产落地规范写成文档，
再用一个零第三方依赖的 Python PoC 把最容易漏的工程问题写成可验证的代码。

当前状态：`poc/` 已实现扇出-汇聚、三级预算、幂等、退避重试、冲突裁决、
断点续跑、并发配额、工具白名单与按任务凭证、高危操作审批、回归回放与看板指标，
123 个用例，CI 跑 unittest + 回归回放。真实场景与真实模型基线还在推进中，
进度见 [任务进度清单](./任务进度清单.md)。

## 文档阅读顺序

1. [多智能体编排 · 拓扑与协作范式](./多智能体编排-拓扑与协作范式.md) —— 先建立概念框架
2. [多智能体编排框架横向对比](./多智能体编排框架横向对比.md) —— 6 框架 × 8 维度
3. [多智能体编排生产落地 Checklist](./多智能体编排生产落地-checklist.md) —— 通信/状态/可靠性/成本/可观测/安全
4. [任务进度清单](./任务进度清单.md) —— 各阶段完成度与下一步
5. `docs/adr/` —— 架构决策记录

## PoC 快速开始

```bash
cd poc
PYTHONPATH=src python3 -m orchestra.cli --runs 2   # 跑两次，第二次应全部命中缓存
PYTHONPATH=src python3 -m orchestra.replay        # 回归回放，与基线比对
python3 -m unittest discover -s tests -v          # 123 个用例
```

详细说明、设计取舍和已通过的判据见 [poc/README.md](./poc/README.md)。

## 参与讨论

- 待办与改进建议走 [Issues](https://github.com/MeetPerfect/multiagent-orchestration/issues)，
  每条都写了背景、建议和验收标准。
- 还没拍板的设计问题走 [Discussions](https://github.com/MeetPerfect/multiagent-orchestration/discussions)，
  结论沉淀后转成 ADR 或 Issue 落地。
