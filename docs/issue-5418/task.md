# Tasks: Issue #5418

- [x] Task 1: 排队元数据与状态流转
  - Acceptance: requeue/delivered/retry/expired 可持久化，TTL/去重键可读。
  - Verify: `pytest tests/runtime/test_issue_5418_a2a_queue_unreachable.py -q`
  - Files: `src/domains/runtime/event_store.py`

- [x] Task 2: 派发入口不可达转排队
  - Acceptance: queue=true 无引擎返回 queued_count>0；queue=false 仍 failed。
  - Verify: 同上新增用例 `test_queue_true_no_engine_requeues_in_place` / `test_queue_false_no_engine_still_fails`
  - Files: `src/api/a2a_dispatch.py`

- [x] Task 3: 恢复续投与退避/TTL
  - Acceptance: reconcile 成功写 delivered；仍失败回 queued 退避；超时 failed+expired。
  - Verify: 新增 reconcile 三条用例
  - Files: `src/domains/runtime/pipeline/event_pipeline.py`

- [x] Task 4: 入口与查询可观测
  - Acceptance: A2A/跨流水线响应 queued 字段；status 暴露 queue_state/dedup_key/TTL/delivered_at。
  - Verify: `pytest tests/runtime/test_issue_329_cross_pipeline.py -q`
  - Files: `src/domains/runtime/routes/webhook.py`

- [ ] Task 5: 自审查 + 提交 + PR
  - Acceptance: lint/架构通过、增量敏感扫描 0 命中、PR 基于 weekly-mys。
  - Verify: `make lint`、`python3 scripts/check-arch.py`、`grape git push`