# Plan: Issue #5428 — 队列积压告警口径修正

## 改动清单

| # | 文件 | 改动 |
|---|------|------|
| 1 | `deploy/alerts.yml` | GrapeTaskQueueBacklog：expr `grape_task_queued > 10` → `sum(max by (source)(grape_task_queued)) > 10`；注释补口径说明（max by (source) 去重多进程重复上报 → sum 全平台总积压；阈值 10 = 全平台总积压；与应用侧按仓库维种子规则 task_queue_backlog 的边界）；description 文案同步总积压口径 |
| 2 | `deploy/alerts.yml` | GrapeTaskStuck：expr `grape_task_stuck > 0` → `max by (source)(grape_task_stuck) > 0`（去重防多进程重复实例，语义不变） |
| 3 | `deploy/grafana/dashboards/grape-task-pipeline.json` | 「当前排队」stat 面板：`sum(grape_task_queued{env=~"$env"})` → `sum(max by (source)(grape_task_queued{env=~"$env"}))` |
| 4 | `deploy/grafana/dashboards/grape-task-pipeline.json` | 「队列深度（按来源）」面板三条查询 `sum by (source)(grape_task_*)` → `max by (source)(grape_task_*)`（同一 DB 快照被多业务进程重复导出，max 去重后即为真实值，无需再 sum） |
| 5 | `tests/deploy/test_issue_5428_alerts_backlog.py` | 新增：规则 expr/注释/description 口径守卫 + dashboard 两处查询口径守卫 + 分散积压语义断言（旧口径不触发/新口径触发的静态差异记录） |

## 聚合口径推导（验证记录）

- `grape_task_queued` 带 `source` 标签（agent_type：vod/issue/coding/qa/sre…），由多业务进程（mgmt/event/worker/insight）各自 /metrics 重复导出同一 DB 快照（实测 8 条 series）。
- 裸 `grape_task_queued > 10`：单条序列告警 = 单类 agent 队列 > 10。分散积压 vod=8 / issue=9 / coding=7（总 24）时每条序列均 ≤ 10 → 不触发（少报）。
- 裸 `sum(grape_task_queued)`：按进程数放大（24 × 8 series 进程数 = 虚高）→ 不可用。
- `sum(max by (source)(grape_task_queued))`：先按 source 取 max 去重（8 条 series 塌缩回每 source 1 条真实值），再求和 = 8+9+7 = 24 → 与库内 `status='queued'` 行数一致，且多进程重复上报不再翻倍。
- Stuck 存在性语义：`max by (source)(grape_task_stuck) > 0` 逐 source 去重后仍逐 source 实例告警，去重防同一次卡住被多进程产生重复实例。

## 测试 seam

公开接口 = 部署物本身（alerts.yml 规则定义 + dashboard JSON 查询表达式），沿用 `tests/deploy/test_issue_3751_alerts_yml.py` 先例：yaml.safe_load 解析断言 expr/labels/annotations + 原文注释块断言。promtool 本机不可用时以 yaml 结构校验兜底，并在 PR 中注明（QA/SRE 侧可用 promtool 复核）。

## 提交切分（TDD 红/绿）

1. `test(#5428)`: 新增失败测试（口径守卫，当前实现红）
2. `feat(#5428)`: alerts.yml + dashboard 实现使其转绿
3. `docs(#5428)`: spec/plan/task 落盘（与测试同 PR）
