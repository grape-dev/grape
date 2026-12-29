# Task: Issue #7539

> This doc contains no real IP, domain, password, account or token.

- [x] `issues_center`：放开 `failed` 作为 awaiting-input 来源，迁移写事件（actor/reason/prev_status）。
- [x] `issues_center`：新增 `reactivate_issue_from_failed`（幂等、写事件）。
- [x] `routes/issues.py`：awaiting-input 409 suggestion 给出可执行命令与参数；新增 `issues_reactivate` 端点。
- [x] 鉴权：reactivate 复用会话 token repo 作用域 + 绑定场景节点 agent_type 校验。
- [x] 契约：登记 session-only operation、再生 OpenAPI 副本/基线、更新 API 文档。
- [x] 测试：failed 迁移/恢复/幂等/事件/409/鉴权回归用例。
- [x] 自审查 + 七项电池 + 建 PR + 通知 QA。
