# Spec: Issue #5428 — P2 队列积压告警口径修正（GrapeTaskQueueBacklog）

> 来源：Issue #5428 评论（id 206698672，Issue Agent 发布，评级 ready）。本文件为仓内落盘副本，权威以 Issue 评论为准。

## Objective
修正 P2 告警 GrapeTaskQueueBacklog 的求值口径：当前 `expr: grape_task_queued > 10`（deploy/alerts.yml:152）实际语义是「单类 agent 队列 > 10」，跨 source 总积压被少报 2~3 倍（实测最高 -64%）；修正后告警值应等于全平台总排队量。用户：平台运维/SRE（影响容量类积压问题的发现时效）。成功标准：积压分散在 ≥2 个 agent_type 时告警可按真实总量触发，`$value` 与库内 `status='queued'` 行数偏差 <5%。

## Scope

### In Scope
1. `deploy/alerts.yml` GrapeTaskQueueBacklog：expr 改为 `sum(max by (source)(grape_task_queued)) > 10`；description 文案同步为总积压口径；规则注释补一行口径说明（先按 source 去重多进程重复上报，再求和；阈值 10 = 全平台总积压）。
2. 同类多 source 指标体检：`GrapeTaskStuck`（deploy/alerts.yml:13）同样被多业务进程 /metrics 重复上报，改为 `max by (source)(grape_task_stuck) > 0`（语义保持「任一 source 存在卡住任务」，逐 source 实例去重防重复告警）；`grape_task_running` 仓内规则未引用，无改动项。
3. Grafana 任务管线看板 `deploy/grafana/dashboards/grape-task-pipeline.json`：总排队 stat 面板裸 `sum(grape_task_queued{env=~…})` 改 `sum(max by (source)(grape_task_queued{env=~…}))`；「队列深度（按来源）」面板的 `sum by (source)(…)` 查询同步加 max 去重。
4. 注释/说明写明与应用侧按仓库维种子规则 `task_queue_backlog`（src/domains/insight/observability/alerts.py，metric=task_queued、阈值 10/for 600s）的口径边界：Prometheus 规则 = 全平台按 agent_type 总积压；应用侧 = 单仓库维度；两者并行、语义不同。

### Out of Scope
- 指标采集端（observability gauge 上报逻辑）改动。
- 应用侧 task_queue_backlog 种子规则的行为/阈值调整。
- 告警通知通道与洪泛治理。
- Grafana 卡死/运行 stat 面板（本 Issue 仅约束排队类口径；Stuck 告警规则侧已一并去重）。

## Technical Approach
总量语义查询统一为「先 `max by (source)` 去重（同一 DB 快照被多业务进程重复导出，实测 8 条 series），再 `sum`」；「存在性」语义（stuck>0）仅加去重、不改实例粒度。

## Acceptance Criteria
- [ ] `deploy/alerts.yml` GrapeTaskQueueBacklog expr 为跨 source 总积压口径，`promtool check rules` 通过
- [ ] 分散积压场景（vod=8/issue=9/coding=7，总 24）验证：新口径 `$value≈24` 可触发、旧口径（单类 max=9）不触发的差异被验证记录
- [ ] 多进程重复上报下告警值不翻倍、不产生重复告警实例
- [ ] GrapeTaskStuck 去重后仍能逐 source 正常触发
- [ ] dashboard 排队面板与规则口径一致；description 文案与实际口径一致
- [ ] 规则注释含口径说明及与应用侧种子规则的边界说明
