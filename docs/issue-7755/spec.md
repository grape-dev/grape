# Issue #7755 — 需求规格：首批 4 个运行域巨型函数结构性拆分

## 目标
将运行域任务编排主链路首批 4 个巨型函数拆分为「入口 + typed 状态 + 阶段函数」，
消除隐式状态袋，并扩展静态门禁固化规则。

## 范围
- `_redispatch_event`（`routes/events.py` → 业务实现下沉 `pipeline/redispatch_flow.py`）
- `fail_task`（`engine/service.py`）
- `complete_task`（`engine/service.py`）
- `_cross_pipeline_handoff`（`routes/webhook.py`）

## 结构约束
- 入口函数 ≤80 行；阶段函数与拆分辅助函数 ≤150 行。
- 显式 slotted state（`build_annotations` / `init_slotted`），阶段函数单 `state` 入参，
  无默认参数、无 `locals()`、无 `**kwargs` 状态袋。
- 路由层仅保留解析、鉴权、委托；重派业务逻辑位于 `pipeline/redispatch_flow.py`。

## 行为与门禁
- 行为锚测试覆盖 `fail_task` / `complete_task` 终态幂等与事件终态不动，
  `_redispatch_event` 路由委托，handoff 场景校验短路。
- `scripts/check_pipeline_contract.py` 扩展入口/阶段行数、单 state 签名及状态袋检查，
  接入 `make lint`。
- 既有锁块形态不变；`check_lock_heavy_ops.py` / `check_read_path_lock.py` /
  `check_import_boundaries.py` 全绿。

## 后续批次（不在本 PR）
- `enqueue_task`（546 行）
- `_check_stale_queued_tasks`（477 行）
- `claim_by_tag`（457 行）
- `get_event_detail`（489 行）
- repogit：`_ensure_issue_worktree_impl`（1043 行）、`ensure_repo_base`（395 行）、
  `ensure_worktree_git_writable`（312 行）
- `routes/issues.py`：`_query_pr_subscription_events`（335 行）
