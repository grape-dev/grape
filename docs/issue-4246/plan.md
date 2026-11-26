# Plan: Issue #4246 — 未托管仓库读接口统一 403

> 基线 `arch-weekly-11-ljt`（原 `arch-weekly-11-yaw`，Issue #4246 改基后重建）。

## 现状
- `get_repo_project_info` 仅校验身份/会话作用域，未托管仓库仍返回 200。
- `get_gitcode_repo_config` 仅校验身份，遍历 `managed_repos` 未命中不报错，返回 200。
- dashboard / pipeline 通过 `check_repo_access` 对未托管仓库返回 403，但错误体只有通用 `code=403`。

## 改动切片

### 切片 1：共享托管校验
- `src/domains/mgmt/user/db.py`：`managed_repo_exists(repo_key)` —— 候选前缀探针查 `managed_repos`，只判定全局托管。
- `src/domains/mgmt/repo_hosting.py`：`UnhostedRepoError`（HTTPException 子类，403 + 标准错误体）、`is_repo_hosted`（查询异常失败开放，保持旧读兼容）、`ensure_repo_hosted`。

### 切片 2：读接口接入
- `src/domains/mgmt/routes/repos.py`：project-info 在作用域校验通过后 `ensure_repo_hosted`；作用域错误体 `code=scope_mismatch`。
- `src/domains/mgmt/routes/settings.py`：get_gitcode_repo_config 先 `ensure_repo_hosted`，未托管不再进入取券链。
- `src/api/deps.py`：`check_repo_access` 在用户无权限时，若仓库全局未托管抛 `UnhostedRepoError`，否则保持通用 403。

### 切片 3：错误处理器
- `src/api/exception_handlers.py`：注册 `UnhostedRepoError` → 403 `{"detail": {code:"unhosted", host_required:true, repo, message}}`。

### 切片 4：测试
- 新增 `tests/mgmt/test_issue_4246_unhosted_repo_parity.py`：四接口未托管 403 / 已托管 200 / 作用域不匹配 403 `scope_mismatch`。
- 更新 `tests/mgmt/test_repos_session_project_info.py`：会话 token 用例对象登记为已托管仓库。

### 切片 5：复审收敛（PR #2258 R1-R3）
- `src/domains/mgmt/user/db.py` 新增 `managed_repo_exists_any_ci(candidates)`：候选集 + `LOWER(repo_key)` 大小写不敏感判定，且**不吞异常**（`LockAcquireTimeout` 上抛）。
- `repo_hosting.is_repo_hosted` 收敛为单一三态入口：候选集走 `repo_key_candidates_ci`（#3397 读取口径）→ `managed_repo_exists_any_ci`；`LockAcquireTimeout` 原样上抛（#4295 → 503 + `Retry-After`），其它查询异常按已托管失败开放。
- `.github/workflows/lint.yml` 登记本单回归 step（与「测试」段同一命令）。
- 文档标注错误体信封层（`detail.code`）；`check_repo_access` 文档注明 tk_ 通道不产生 `unhosted`。

## 验证
- `python -m pytest tests/mgmt/test_issue_4246_unhosted_repo_parity.py`（15 passed）
- 回归：project-info 会话、scene_policy、efficiency board、check_repo_access 前缀用例。