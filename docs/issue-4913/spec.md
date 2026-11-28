# Issue #4913 Spec 落地摘要

## 目标
补齐 A2A 派发与任务落库幂等：同一 Issue 相同派发的重复请求只产生一次有效执行，
closed/终态 Issue 派发前拒发并留痕，run_id 全局唯一且冲突显式报错，事件/任务/评论
时间戳统一 UTC、附件清单同源。

## 验收
- 相同 payload 连续两次派发（含跨 120s 窗口）只产生 1 个 task，重试带 `dup_of`。
- closed/终态 Issue 拒发、有可读原因、不建 task、`event_skipped` 可追溯。
- 并发下 run_id 全局唯一，冲突返回 `RUN_ID_CONFLICT` 而非静默复用。
- 事件/任务/评论时间戳 UTC、附件清单共用规范化口径。
- 现有测试通过，新增测试覆盖上述场景。

## 目标分支
`weekly-mys`
