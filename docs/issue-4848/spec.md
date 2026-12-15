# Spec — Issue #4848 沙箱引擎健康分自愈复位与双维度透出

## Objective
消除「引擎 online、心跳正常、却因健康分长期低于阈值 30 被 `claim_by_tag` 拒派、
零吞吐」的自锁：在**平台侧拒绝已不计入引擎失败**（本基线由 #4888 的
`failure_category='sandbox_resource'` 结构化标记 + 失败入口回队 + 历史订正落地）之后，
补齐沙箱引擎的**自愈路径**与卡片**双维度（健康分 / 是否被拒派）**表达。

## 现状（开发基线 dev-zj）
- `health_scorer._aggregate_task_rows` 已把 `failure_category='sandbox_resource'`
  的行透明跳过（#4888）：平台 throttle / 130597 / no more resource 不再计入
  `total/failed/failed_effective/consecutive_failures`。
- 但缺口仍在：
  1. 被排除的平台侧拒绝**没有单独计数**，健康数据里看不到「拒了多少次」；
  2. 沙箱引擎生命周期短于 72h 失败衰减窗口，一旦因自因失败跌到阈值下，**仍无自愈
     路径**（`probe_ok_streak` 只把连败按 0 计，不赦免已计入 `failed_effective` 的
     失败；人工 `reset_health` 之外的自动通道不存在）；
  3. 场景 `engine-status` 条目只给健康分/原因文案，没有「当前是否被拒派」的显式
     布尔字段，online + 低分容易被读成「健康、只是没排到」。

## Scope
- A（主）沙箱引擎自动复位：`runtime_type` 为 `sandbox/cloud`（或 `runtime_info` 带
  `provider_id/platform/template_id`）、心跳在线、当前**确会被拒派**（分数 < 阈值或
  连败达上限）、近 N 分钟**无自因失败**、距上次复位超 N 分钟 → 复用
  `agent_runtimes.health_reset_at` 赦免语义写复位点，当轮按新窗口重算。
  判据与 `is_healthy`/`_derive_health_flag` 同源（在 probe 证据豁免之后计算），
  probe 证据只作审计线索——它若新鲜已把连败按 0、分数下限抬到 50，再作自愈门槛
  会让通道永远不可达。
  N 默认 30 分钟（产品默认：#4848 的沙箱引擎生命周期短于 72h 衰减窗口；窗口过短
  形成「复位→派发→再失败」抖动，过长则短生命周期引擎持续自锁），env
  `HEALTH_SANDBOX_AUTO_RESET_QUIET_MINUTES` 可调，`<=0`/坏值回落默认；另有
  `HEALTH_SANDBOX_AUTO_RESET=0` 显式关停。复位同时自增
  `grape_runtime_sandbox_health_auto_reset_total` 计数器并落
  `grape_t_engine_lifecycle_audit`（kind=`health_auto_reset`）。
- B（观测）健康统计新增 `failed_platform` / `failed_platform_effective` /
  `last_self_failure_at`，并由 `_compute_and_persist` 透出为
  `failed_platform_tasks` / `failed_platform_tasks_effective` / `last_self_failure_at`
  / `health_auto_reset_at`；平台侧拒绝计数变化时留一条 info 日志（不逐轮刷屏）。
- C（双维度）`GET /scenes/{scene_id}/engine-status` 的每个引擎条目新增
  `dispatch_blocked`（bool）与 `dispatch_block_reason`：派发判定可用时取反
  `dispatch_eligible`（与派发错误体同源），判定降级时回退 `health_abnormal`。
- D（卡片）场景流程配置页引擎徽章在「被拒派」时追加拒派标记，与健康分并列展示。
- E（测试）新增 `tests/runtime/test_issue_4848_sandbox_health_selfheal.py` 覆盖统计
  口径、触发/不触发矩阵、复位后分数回升、卡片字段。

## Out of Scope
- 不重新实现平台侧失败的**分类**逻辑：`sandbox_resource.classify_failure` 已在
  #4888 落地（结构化只认 `failure_info`，业务 `result_text` 含 throttled 不误判）。
  本单只消费其 `failure_category` 结果。
- 不新增 `agent_tasks` / `runtime_health_scores` 列：自动复位复用既有
  `health_reset_at`，计数走计算态透出 + #4888 既有 `SANDBOX_RESOURCE_STATS`
  观测出口，零迁移。
- 不改 `is_healthy` / `HEALTH_SCORE_THRESHOLD` / 72h 衰减 / 小样本豁免语义。
- 不改 `#4814` 认领准入容量闸与 `#4460` 活跃度守卫。

## 关键设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| 自愈机制 | 复用 `health_reset_at`（与人工 reset 同口径） | 交集窗口语义已存在，零 schema 变更；人工/自动同一审计点 |
| 触发条件 | 沙箱类 + 在线 + 会被拒派（与 `is_healthy` 同源，probe 豁免之后）+ 近 N 分钟无自因失败 + 距上次复位 > N | 缺一不可：不掩盖真实故障、不刷写、不在健康时清历史；判据同源避免对已健康引擎写赦免点 |
| 平台拒绝与自因的区分 | 消费 #4888 的 `failure_category` | 已有结构化真源，避免第二套判定漂移 |
| 计数落点 | 计算态数据 + 既有 obs stats，不加列 | 迁移成本/风险高于收益；card 需要的是「是否被拒派」 |
| 双维度字段 | `dispatch_blocked` 取反 `dispatch_eligible`，降级回退健康异常 | 与派发错误体同源，页面与派发拒绝不再口径分叉 |
| 前端改动范围 | 仅徽章追拒派标记（i18n key + cacheVer/ratchet 同步） | 不重塑卡片布局，最小可见面 |
| 观测面 | 指标计数器 + 生命周期审计行 | 自动复位是改变派发资格的生产写操作，必须可告警、可复盘 |
| 读路径触发 | 允许（`GET /admin/machine-health` 现算），仅对确会被拒派的引擎生效 | 运维轮询不改变健康引擎状态；提供 env 关停开关 |

## Acceptance Criteria（均已在 `task.md` T1–T7 闭合）
- [x] 平台侧拒绝行（`failure_category='sandbox_resource'`）不计入
  `failed_effective/consecutive_failures`；`failed_platform` 单独可观测。
- [x] 沙箱引擎（online + 心跳正常 + 近 30 分钟无自因失败 + 当前会被拒派）在健康刷新
  当轮自动复位，`health_score` 回升、`health_abnormal=False`，`failed_tasks` 等审计
  口径保留；`health_reset_at` 有痕迹，日志可检索 `[SANDBOX_AUTO_RESET]`。
- [x] 非沙箱引擎、失联引擎、仍健康引擎、近 N 分钟有自因失败、刚复位过的引擎**都不**
  自动复位（不被误杀/不刷写）。
- [x] `engine-status` 条目同时透出 `health_score` 与 `dispatch_blocked`
  （+ `dispatch_block_reason`）；派发判定降级时回退健康异常口径。
- [x] 场景引擎徽章「健康分」与「拒派中」并列可见；i18n 中英齐备、cacheVer/ratchet 同步。
- [x] 既有 `tests/runtime/test_health_scorer.py`、`test_issue_4888_sandbox_resource.py`
  不回归（基线既有失败项除外，见任务记录）。