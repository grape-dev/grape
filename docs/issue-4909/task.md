# Tasks: Issue #4909

- [x] S1 fingerprint 幂等：`compute_dispatch_fingerprint`（repository+issue+agent+payload 规范化摘要，剔除易变字段）；事件扫描预检；payload 写入 `dispatch_fingerprint`；completed 命中幂等返回已有事件，不建第二个 task。
- [x] S2 closed 门禁：`check_issue_closed`（DB status → VCS 实时 state，读失败 fail-open）；A2A 入口拒绝并返回 `issue_closed` + `event_skipped` 留痕，跨流水线同样生效。
- [x] S3 并发唯一：`grape_t_a2a_dispatch_fingerprint UNIQUE(repo_key, fingerprint)` 原子占位（迁移 202611280003）；INSERT 冲突复查 + 窗口过期/失效事件回收；`ensure_task_run` 条件 UPDATE 单一 run_id；`new_unique_task_id` 撞号重试。
- [x] S4 口径统一：events/detail/台账共用 `normalize_event_time`（含 `completed_at`）；detail `attachments_count` 取仓库级批量附件映射，与列表卡片同源。
- [x] S5 回归测试：`tests/runtime/test_issue_4909_dispatch_idempotency.py` 四类用例 + 既有 A2A 门禁/排队/幂等用例基线不回归 + 迁移守卫/架构门禁。