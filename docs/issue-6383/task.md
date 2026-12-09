# Task: Issue #6383

- [x] T1 `auth_caps.SESSION_TOKEN_SCOPE_DENIED` 常量 + `git_repo_api` 引用
- [x] T2 字段面常量归一并生成 `pulls update` 契约 description / `x-session-token-write-fields`
- [x] T3 `allow_cross_issue` 会话通道 403（专用分支 + 统一码）
- [x] T4 PR 归属 403（关联 Issue / 台账来源任务 / head 分支三信号）
- [x] T5 越权 403 码统一（state / 未知字段 / allow_cross_issue / 归属 / 路由级 reason）
- [x] T6 新增 tests/api/test_issue_6383_pulls_update_scope_contract.py（契约同源 + 放行/拒绝矩阵）
- [x] T7 更新 #6025 / #4992 用例断言与 #6025 spec 注记
- [x] T8 `pytest tests/api tests/runtime` + standards_check + replay_check
- [ ] T9 提交 / 建 PR / Issue 评论 / A2A QA
