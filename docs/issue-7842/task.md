# Issue #7842 — 任务拆解（Task）

| # | 任务 | 状态 | 验证 |
|---|------|------|------|
| 1 | 未托管仓库写守卫 `is_repo_hosted` → 403 `unhosted` | 完成 | `tests/authz/test_authz_shadow_rollout.py` |
| 2 | `/api/authz/effective` 本人主体豁免、他人 fail-closed | 完成 | `tests/authz/test_authz_read_guard.py` |
| 3 | `sandbox_admin` 统一 `require_no_session_token_or_admin` 与管理员判定常量对齐 | 完成 | `tests/api/test_issue_6618_sandbox_admin_mgmt_routes.py`、`tests/mgmt/test_sandbox_admin_write_audit.py` |
| 4 | `repos` 场景推荐配置与 bot-token 校验顺序、`scenes/{id}` 读守卫 | 完成 | 源码核对（`repos.py`、`scenes.py`） |
| 5 | 权限页无组织读权限保留个人权限与 `org_no_access_hint` 文案 | 完成 | `tests/js/test_authz_permissions_no_access_view.js` |
| 6 | 组织页二级页签层级样式，主 tab / 深链不变 | 完成 | 同上 + 权限页样式 |
| 7 | 前端缓存键按 arch-weekly-11-yaw 源树重算同步冻结表 | 完成 | `tests/api/test_frontend_bundle_source_ratchet.py`、`tests/api/test_frontend_cache_version_ratchet.py` |