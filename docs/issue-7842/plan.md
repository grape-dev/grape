# Issue #7842 — 实现方案（Plan）

## 现状核对

目标基线 `arch-weekly-11-yaw` 已通过 dev 同步包含 PR #4545 的 6 项修复主体；
逐项核对实现与验收用例后，仅 `sandbox_admin` 管理员判定使用字面量 `"admin"`，
与 daily 最终版本使用 `TOKEN_TYPE_ADMIN` 常量存在差异。

## 改动

1. `src/domains/mgmt/routes/sandbox_admin.py`：`_require_admin` 使用 `deps.TOKEN_TYPE_ADMIN`
   常量，与 daily 版本保持一致，行为不变。
2. 补齐 `docs/issue-7842/{spec,plan,task}.md` 记录范围、决策与验证命令。

## 验证

- `python3 -m pytest tests/authz/test_authz_read_guard.py tests/authz/test_authz_shadow_rollout.py tests/mgmt/test_sandbox_admin_write_audit.py tests/api/test_issue_6618_sandbox_admin_mgmt_routes.py tests/api/test_frontend_bundle_source_ratchet.py tests/api/test_frontend_cache_version_ratchet.py -q`
- `node tests/js/test_authz_permissions_no_access_view.js`

## 决策记录

- 目标基线权威值为 `arch-weekly-11-yaw`，前端缓存键沿用该基线重算后的冻结表，
  不照搬 daily 旧数值。
- `scenes/{id}` 读守卫保持在场景解析之前（PR #4545 复审结论），未授权调用方不得
  通过错误码差异枚举仓库场景。