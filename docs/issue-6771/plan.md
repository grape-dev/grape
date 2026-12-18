# Plan — Issue #6771

## 方案

1. 在 `a2a_sha_authority` 引入 `normalize_pr_ref()`：`0`/`#0`/空 → 空串，
   正整数原样，非法非数字原样交下游显式拒绝。`build_sha_authority_payload`
   以它决定是否走 PR 查询，从根上消除 `pr_number=0 → invalid_pr_number`。
2. `a2a_dispatch.apply_a2a_sha_authority` 用同一归一：字符串 `"0"` 与数字 `0`
   行为一致，非建 PR 卡仍被 `_needs_base_sha_resolution` 拦下。
3. `POST /api/a2a/base-sha/resolve`：
   - `pr_number` 归一，`0` 视为无 PR 放行；非数字仍 400。
   - 新增可选 `task_id`：`_a2a_task_anchor()` 反查仓库/需求/事件，锚点仓库与
     入参不一致返回 `task_repo_mismatch`；缺 issue/event 时用锚点补齐。
   - 返回新增 `spec_ready`；携 task 时回读 `commit_binding_view` 输出
     `runtime_binding`/`workspace_id`/`task_sha` 与 `environment_ready`
     （仅 `verified` 为真）。读回失败按 `unverified` + `commit_binding_read_error`。

## 影响面

- `src/domains/runtime/engine/a2a_sha_authority.py`（归一 helper + build 入口）
- `src/api/a2a_dispatch.py`（派发入口归一）
- `src/domains/runtime/routes/webhook.py`（body 增 `task_id`、端点归一与就绪回读）
- `docs/issue-6771/*`、`tests/runtime/test_issue_6771_*`

## 兼容性

- 正整数 PR 路径不变；`pr_number` 为空的行为与既有 `str(0 or "")` 一致。
- 端点新增字段为增量，旧调用方不受影响；`ok` 语义保持「base 已解析」。