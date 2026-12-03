# Issue #5357 方案设计

## 单点改动
- `src/api/a2a_dispatch_idempotency.py`
  - 新增 `check_issue_lifecycle`：先读运行库 `issue.status`，`cancelled/canceled`
    判为任务终止；若 VCS 同时确认 Issue closed，则升级为 `issue_closed`；
    其余交给既有 `check_issue_closed` 判定。
  - 新增 `record_dispatch_block_skip` 统一留痕（区分 task_status / issue_state）。
  - 新增原因码常量 `A2A_TASK_CANCELLED_REASON` / `A2A_TASK_FAILED_REASON`，
    `ISSUE_TASK_BLOCK_CODES` 汇总同族码；`failed` 不拦截以保留重试语义。
- `src/domains/runtime/routes/webhook.py`
  - `POST /api/a2a` 原 closed 门禁替换为生命周期门禁，按码返回
    `task_cancelled` / `issue_closed`，回填 `task_status` / `issue_state`、
    `reason_code`、`error_code`、`hint`。
  - 保留 #4933 `issue_cancelled_recoverable` 放行分支。
- `src/kernel/repo_key.py`
  - 新增 `A2A_TASK_CANCELLED` / `A2A_TASK_FAILED` / `A2A_ISSUE_CLOSED` 并纳入
    `A2A_ERROR_CODES`（`A2A_ISSUE_CLOSED` 与 #5260 同名口径）。
- 契约/文档：`contracts/a2a_handoff_response.schema.json`、
  `docs/openapi/12-a2a.md`、`help/api/12-a2a.md` 补充新码与上下文字段。

## 风险与兼容
- 保持 HTTP 200 / `handoff_result=rejected` 兼容口径；新增字段为可选，不破坏旧调用方。
- `detail.status` 等既有字段保留，`test_issue_2555` 契约不回退。
- `failed` 单据仍可重派（与 #4909 指纹去重口径一致）。

## 测试
- 新增 `tests/runtime/test_issue_5357_a2a_lifecycle_error_codes.py` 覆盖三类码与
  上下文/恢复指引/错误码断言。
- 回归：`test_issue_4909`、`test_issue_4913`、`test_issue_2555`。