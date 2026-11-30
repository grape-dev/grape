# Issue #4913 Spec 落地摘要

## 目标
补齐 A2A 派发与任务落库幂等：同一 Issue 相同派发的重复请求只产生一次有效执行，
closed/终态 Issue 派发前拒发并留痕，run_id 全局唯一且冲突显式报错，事件/任务/评论
时间戳统一 UTC、附件清单同源。

## 验收
- 相同 payload 连续两次派发（含跨 120s 窗口）只产生 1 个 task，重试带 `dup_of`。
- closed/终态（closed/done/cancelled/completed）Issue 对任意目标 agent 拒发、
  有可读原因（reason=`issue_closed`）、不建 task、`event_skipped` 可追溯。
- 并发下 run_id 全局唯一，冲突返回 `RUN_ID_CONFLICT` 而非静默复用。
- 事件/任务/评论时间戳 UTC、附件清单共用规范化口径。（AC4 本期降级，见下）
- 现有测试通过，新增测试覆盖上述场景。

## AC4 降级范围（本期）
- 时间：仅事件写入使用 `time_utils.utc_now_iso()` 统一 UTC；任务表 `created_at`
  仍由 DB 默认值、VCS 评论时间仍由 VCS 平台产出，本期不改造这两处产出源。
- 附件：`canonical_attachments` 用于 ①生产指纹 `canonical_payload`（附件顺序不
  改变 `compute_dispatch_fingerprint`）②`GET /api/events/detail/{seq}` 读侧归一化；
  `events.payload` 存量形状不被改写，避免破坏按字符串读取的历史消费方。
- 因此本期不提供「事件/任务/评论三处对比」用例，改为事件侧读写与指纹口径用例。

## 目标分支
`weekly-mys`
