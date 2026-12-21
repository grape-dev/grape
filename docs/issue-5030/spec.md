# Issue #5030 Spec — 任务落库缺 event_type 致 DEVOPS_EVENT_TYPE 契约恒失效

> 来源：Issue #5030 已发布 Spec（Issue Agent 评论 205076343，目标基线 weekly-13 复核仍适用）。

## 目标
任务落库链路写入真实 `event_type`；worker/池化读侧在 `task.event_type` 为空时按
`event_seq` 从 `events.event_type` 回填；运行时契约缺失检查按适用性分级，只对「必知量
真缺失」告警。使直派（direct）与池化（pool）两条路径都能拿到权威 `DEVOPS_EVENT_TYPE`。

## 现状（weekly-13 复核）
| 环节 | 现状 | 后果 |
|------|------|------|
| 直派落库 | `_create_direct_task` 硬编码 `event_type=""`（event_pipeline.py） | 任务行恒空 |
| 池化入队 | `enqueue_task` 依赖调用方传值，重派/订阅等路径传空 | 空值继续入库 |
| 远端 worker | 只读 `task.event_type`，无 `local_claimer` 的重建兜底 | 注入 `DEVOPS_EVENT_TYPE=""` |
| 取键口径 | 多处只读 `evt["type"]`，events 表重建的 evt 只有 `event_type` 键 | 重建路径取空 |
| 契约检查 | 全部变量一律 WARNING；PR 伪卡片 / 无场景分支仓库持续刷噪声 | 24h 86 条 `DEVOPS_EVENT_TYPE` + 总量 427 |

## 范围（In）
1. 直派 `_create_direct_task` 落库真实 `event_type`（evt 取键 `type`/`event_type`，皆空时按 seq 回查）。
2. 池化 `enqueue_task` 未传值时按 `event_seq` 从 `events` 兜底（失败只记日志，不阻断入队）。
3. worker 读侧 `task.event_type` 为空时按 `event_seq` 回填并落日志（seq → 回填值）；
   claim/claim_by_tag 响应同时下发 `events.event_type`（控制面回填，覆盖远端 worker 本地
   `events` 为空表的拓扑）。
4. `_apply_runtime_env_contract` 告警分级：`GRAPE_ISSUE_ID`（PR 伪卡片/无卡片行）降
   debug、不计缺失，另记独立结构化计数；`DEVOPS_EVENT_TYPE`/`ACCOUNT` 等仍 WARNING，
   文案带 seq/issue/backend。`GRAPE_WORK_BRANCH` 的缺失/不一致走声明一致性校验显式告警。
5. 单测覆盖以上四点。

## 范围（Out）
- 不改 `events` 表结构、不新增数据库迁移；
- 不重构 runtime 调度/池化机制；
- 不改 `DEVOPS_EVENT_TYPE` 语义与下游消费方约定。

## 验收
- 直派任务落库 `event_type` == `events.event_type`，不再空串；
- `enqueue_task` 未传值由 `event_seq` 兜底，失败不阻断且记日志；
- worker 对空值任务回填后 `DEVOPS_EVENT_TYPE` == 回填值，日志含 seq 与回填值；
- 远端 worker（本地 `events` 不可读）经 claim/claim_by_tag 拿到的 `task.event_type` 已由控制面回填；
- PR 伪卡片不报 `GRAPE_ISSUE_ID`（记独立「不适用」计数）；无场景基线分支显式告警；
- `DEVOPS_EVENT_TYPE` 真缺失仍 WARNING 且带定位上下文；
- 上线 24h：`runtime env contract missing: DEVOPS_EVENT_TYPE` 归零，总量降至个位数。