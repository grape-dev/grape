# Plan: Issue #5418

## 方案概述
复用既有 `events.status='queued'` 与 `reconcile_queued_a2a` 持久队列基础设施，把「目标引擎不可达」纳入同一队列：
1. 引擎不可达时**原地复用同一 event seq** 转 queued（不新建失败+排队双行），避免 redispatch 与自动续投重复。
2. `payload._a2a_queue` 增加 `queue_kind=engine_unreachable`、`dedup_key`、`ttl_seconds`、`expires_at`、`next_attempt_at`、`attempts`、`history`。
3. 巡检 reconcile 对无阻塞前序的 engine_unreachable 行按退避时点持续续投；成功后写 delivered，超过 TTL 写 expired 并置 failed 留痕。
4. 入口/跨流水线 handoff 透传 `queue_requested`；listener 异步失败仍是唯一收口点，同样转排队。

## 实施顺序
1. `event_store`：requeue / delivered / retry / expired 元数据函数。
2. `a2a_dispatch`：预判不可达 + 同步失败 + listener 失败转排队。
3. `event_pipeline`：reconcile 续投、退避、TTL 过期。
4. `webhook`：A2A/跨流水线/status 响应与查询字段。
5. 测试 → 自审查 → commit/push/PR。

## 依赖与风险
- 依赖既有 queued 行、drain/reconcile、stage guard 语义；不新增表/列。
- 风险：排错配置错误被误排（仅对确定无引擎场景入队）；续投风暴（退避 + 原子抢占）；重复投递（复用 seq + dedup_key，redispatch 仍走原通道）。

## 验证
- 新增 6 条单测覆盖验收项；跨流水线既有测试；`make lint` / `check-arch.py`。