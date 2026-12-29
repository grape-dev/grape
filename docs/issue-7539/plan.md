# Plan: Issue #7539

> This doc contains no real IP, domain, password, account or token.

## 改动点

### 状态机与核心服务
`src/domains/runtime/issues_center.py`

1. `_AWAITING_INPUT_SOURCE_STATUSES` 增加 `failed`；`declare_issue_awaiting_input`
   新增可选 `actor`/`reason` 参数，真实迁移时写审计事件（`admin_action`，非流水线段）。
2. `_TASK_STATUS_FLOWS[FAILED_ISSUE_STATUS]` 增加 `awaiting_input`。
3. 新增 `reactivate_issue_from_failed`：条件 UPDATE `failed → processing`，清完成字段，
   命中写事件；终态/非可迁移/已在位分别返回 `terminal_status` / `not_transitionable` /
   `already_processing`（重复调用 `changed:false`）。
4. 事件经 `append_event(event_type="admin_action")` 写入，payload 含
   `action`/`prev_status`/`new_status`/`actor`/`reason`；`admin_action` 属既有非流水线段
   事件，不干扰派发/停滞/失败派生判定。

### 路由与鉴权
`src/domains/runtime/routes/issues.py`

1. `issue_awaiting_input`：查询带 `scene_id`，agent 白名单按绑定场景节点动态放行
   （回退 vod/issue），迁移传 `actor`/`reason`；409 `suggestion` 按状态给出具体命令与参数。
2. 新增 `POST /{issue_id}/reactivate`（operationId `issues_reactivate`）：session-only、
   repo 作用域匹配、agent_type 同 awaiting-input 口径；响应 `{ok, issue_id, status,
   changed, reason}`；409 带 `terminal_status`/`not_transitionable` 与可执行建议。

### 契约与文档
- `src/api/openapi.py`：`_SESSION_ONLY_OPERATIONS` 增加 `issues_reactivate`。
- `scripts/regenerate_openapi.py`（含 `--update-baseline`）再生契约副本与基线。
- `help/api/11-issues.md`、`docs/openapi/11-issues.md` 增补 reactivate 端点说明，
  更新 awaiting-input 的 failed 迁移与 409 描述。
- `tests/api/test_openapi.py` `EXPECTED_PUBLIC` 登记 `issues_reactivate`。

## 风险

- 放开 `failed → awaiting_input` 仅改状态不触发派发，避免失败任务被重复派发。
- 恢复入口复用 awaiting-input 的会话仓库作用域 + 场景节点 agent_type 校验，不扩大权限面。
- 事件使用 `admin_action` 留痕，不参与流水线末段/失败信号聚合，避免状态派生回归。

## 测试

- `tests/runtime/test_issues_awaiting.py`：failed 迁移成功、幂等、事件 payload、409 建议。
- 新增 `tests/runtime/test_issue_7539_failed_recovery.py`：reactivate 成功/幂等/事件/
  终态 409/非会话 403/repo mismatch 403/agent 越权 403/自定义场景动态放行。
