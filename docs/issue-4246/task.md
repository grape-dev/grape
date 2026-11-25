# Task: Issue #4246 — 未托管仓库权限口径统一

- [x] 新增共享托管校验（`managed_repo_exists` / `UnhostedRepoError` / `ensure_repo_hosted`）
- [x] project-info 接入托管校验，作用域错误码 `scope_mismatch`
- [x] settings gitcode-repo 接入托管校验
- [x] dashboard / pipeline `check_repo_access` 复用 `unhosted` 错误体
- [x] 注册 `UnhostedRepoError` 全局异常处理器
- [x] 新增矩阵测试（未托管 / 已托管 / 作用域不匹配）
- [x] 更新受影响会话 token 测试
- [x] 回归相关既有测试
- [x] （复审 R1）托管判定改为大小写不敏感候选集（`repo_key_candidates_ci` + `managed_repo_exists_any_ci`）
- [x] （复审 R3）三态判定：`LockAcquireTimeout` → 503，其它查询异常不判未托管
- [x] （复审 R2）回归用例登记 `.github/workflows/lint.yml`