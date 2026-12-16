# Issue #7136 · 任务拆解

| # | 任务 | 文件 | 状态 |
|---|------|------|------|
| 1 | owner → 账号事实解析（仓库元数据 `owner.id` → `/users/{owner}` 回落）| `src/domains/mgmt/vcs/owner_identity.py` | done |
| 2 | 门面导出 + 去掉「登记名等值」的 bot 事实合成 | `src/domains/mgmt/public/__init__.py` | done |
| 3 | bot 判据改账号归属（`owner_id` / `owner_owns_repo` 入参）| `src/kernel/repo_key.py` | done |
| 4 | owner 事实解析接入请求主路径（缓存键含 owner 维度）+ 400 文案 | `src/api/git_repo_api.py` | done |
| 5 | 回归用例（同名属主放行 / 同名陌生人放行 / 真 bot 仍拒 / fail-open / 前缀同口径）| `tests/runtime/test_issue_7136_owner_guard_account_ownership.py` | done |
| 6 | 更新 #5403 中「同名即拒」用例（回归点）| `tests/runtime/test_issue_5403_owner_bot_disambiguation.py` | done |

## 原子提交计划
1. `fix(mgmt): resolve the owner account fact from repository metadata`
2. `fix(repo-key): judge bot ownership by account id, not by name equality`
3. `fix(api): gate the git-repo owner guard on the owner account fact`
4. `test(runtime): cover the same-name owner guard regression`