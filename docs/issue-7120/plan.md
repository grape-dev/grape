# Plan: Issue #7120 — 编码在途互斥 + push 基线校验

## 1. 同 Issue 编码在途互斥（派发入口）

- `event_store.find_inflight_issue_node` 增加 `agent_type` 参数（默认 `issue`，保持
  #6892 语义），使查询可按目标节点类型取同单在途事件。
- `a2a_dispatch_guard.append_guarded_a2a_event`：目标为 `coding` 时，复用同一查询
  取同单在途编码事件（running/dispatched/queued）。命中即返回
  `cross_channel_active`，holder 标记 `mutex_reason=coding_node_inflight_mutex`，
  并附 `inflight_task_id` / `inflight_branch`；写 `event_skipped` 留痕。
  - task id 由 `latest_task_for_event` 读取（queued 事件尚无任务，留空）；
  - 分支按 `feat/issue-<n>[-pr-<p>]` 推导，PR 键取事件 payload 的 `pr_number`。
- `webhook.a2a_endpoint`：`queue=true` 只在非硬互斥时入队；`coding_node_inflight_mutex`
  与 `issue_node_inflight_mutex` 同属硬互斥，直接 409 拒绝，不再落 queued 行。
- `_a2a_guard_skip_response`：`cross_channel_active` 命中编码互斥时，响应/审计
  message 携带在途 task id 与分支，`queueable=False`。

## 2. push 前分支基线校验（pre-push / 服务端 preflight）

- `branch_guard.check_target_base_snapshot`：以 `GRAPE_TARGET_BASE_SHA` 快照为唯一
  基准，对 `feat/*` 交付分支判定本地待推 sha 是否包含快照
  （`merge-base --is-ancestor`）。
  - 无快照 / 非交付分支 / 快照与本地 sha 缺失 → 不判定（放行）；
  - 快照对象本地不可达 → fail-open + 结构化告警（cannot-verify）；
  - 是祖先 → 放行；不是祖先 → 阻断，提示按快照 rebase 后再推。
- 接入 `preflight_push`（服务端自动推送路径）与 `_hook_main`（`grape git push`
  钩子路径），两处同口径。

## 3. 测试（端到端）

- `tests/runtime/test_issue_7120_coding_inflight_mutex.py`：真实 `append_guarded_a2a_event`
  + 真实事件表；覆盖 queued 编码事件阻断新派发、completed/failed 允许重派、
  running 事件 holder 带 task id/分支、`event_skipped` 留痕。
- `tests/runtime/test_issue_7120_push_base_snapshot.py`：真实 git 对象库；覆盖包含快照
  放行、不含快照阻断、无快照/非 feat 分支跳过、快照缺失 fail-open、基线推进不翻转。