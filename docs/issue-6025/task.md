# Task: Issue #6025

- [x] T1 auth_caps: 新增 `PR_UPDATE="pr:update"`，仅 SESSION_TOKEN 登记
- [x] T2 allowlist: `("PATCH", r"/pulls/[^/]+$", PR_UPDATE)`
- [x] T3 update_pull: 会话 token 字段白名单，`state` 非空 → 结构化 403
- [x] T4 通用治理 403 补 `required_credential`/`next_step`
- [x] T5 新增/更新测试：test_auth_caps / test_tko_governance_deny / test_issue_6025_session_pull_update
- [x] T6 lint + check-arch
- [x] T7 建 PR + Issue 评论 + A2A QA