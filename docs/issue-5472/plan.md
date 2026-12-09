# Plan: Issue #5472

## 改动点
1. `src/domains/mgmt/user/repo_manager.py`
   - `validate_repo_bot_credential(provider, repo_key, token, username)`：权限矩阵。
   - `invalidate_repo_bot_credentials(repo_key, provider, reason)`：删 rc bot/webhook +
     清 legacy 列/状态 + audit；best-effort token revoke 钩子。
2. `src/domains/mgmt/public/__init__.py`
   - `purge_repo_credentials(keys, dry_run)`：跨库调用 insight 原语删除/统计凭据行。
3. `src/kernel/repo_cleanup.py`
   - 级联表清单补 `grape_t_repo_credentials`，调用 creds 清理段并计入统计。
4. `src/domains/mgmt/routes/repos.py`
   - host_repo 通用分支：rc 先校验，invalid 清理并回落邀请。
   - host_repo GitHub 分支：rc 校验失败后切回 global/路径 B。
   - repair_host：先校验 rc，失效则清理后按正常邀请/webhook 修复。
   - 新增失败话术分层码 + 未注册失败查询接口。
5. `src/domains/mgmt/user/db.py` + `src/domains/mgmt/schema_ddl.py` + `src/api/db_setup.py`
   - `repo_host_failures` 表、upsert/get/delete。
   - `upsert_host_status` 对未注册仓库写失败表（不写 managed_repos）。
6. `scripts/repair_stale_repo_credentials.py`
   - dry-run 默认、`--execute`/`--limit`/`--batch-size`，逐仓校验+清理+审计报告。

## 风险
- 权限查询瞬时失败不得误删有效凭据：仅 401/403/404/明确权限不足判 invalid，
  网络/5xx/限流判 unknown 且不清理。
- 存量清理默认 dry-run，执行窗口由人工确认。