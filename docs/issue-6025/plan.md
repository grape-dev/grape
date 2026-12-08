# Plan: Issue #6025

## 改动面

| 文件 | 改动 |
|------|------|
| `src/api/auth_caps.py` | 新增动作 scope `PR_UPDATE="pr:update"`，仅登记到 `SESSION_TOKEN` |
| `src/api/git_repo_api.py` | allowlist 增加 `PATCH /pulls/{n}` → `PR_UPDATE`；`update_pull` 端点内字段白名单（`state` 命中即结构化 403）；通用治理 403 补 `required_credential`/`next_step` |
| `tests/test_auth_caps.py` | tk_ 具备 `PR_UPDATE`、tko_ 不具备 |
| `tests/api/test_tko_governance_deny.py` | tk_ 允许 `PATCH /pulls/{n}`；tko_ 仍拒绝 |
| `tests/api/test_issue_6025_session_pull_update.py` | 新增：放行 body/title/labels、state 结构化 403、tko_ 拒绝、通用 403 结构化 |

## 时序

1. auth_caps 登记动作 scope（READ 侧 `has_scope`）。
2. allowlist 登记路由（第一道门）。
3. 端点字段白名单（第二道门：深度防御，不能只靠 allowlist）。
4. 测试覆盖放行/拒绝/结构化形状。

## 风险

- 越权写：字段白名单严格限定 `body/title/labels`，`state` 一律拒绝；新增测试锁定。
- 契约兼容：403 仅新增字段，`error_code` 保持可识别；向后兼容。