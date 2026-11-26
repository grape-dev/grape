# Issue #4087 · 实现方案

## 改动点
| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/direct_executor.py` | 删除 exec_account 覆盖块；注入 REPO_IDENTITY_SOURCE |
| `src/kernel/repo_key.py` | 新增 `validate_owner_repo` / `repo_identity_source` / `resolve_repo_identity` 与结构化错误码 |
| `src/api/git_repo_api.py` | `_repo_token` 出站硬校验（400 INVALID_REPO_FULL_NAME / REPO_OWNER_IS_BOT）+ 404 短熔断告警 |
| `src/api/middleware.py` | `/api/git-repo/` 空段（双斜杠）预路由拦截 → 400（不再 405） |
| `src/domains/runtime/pipeline/event_pipeline.py` / `scheduler.py` | env 注入 REPO_IDENTITY_SOURCE |
| `src/domains/runtime/engine/repogit.py` | `ensure_issue_worktree` 建树前 `git worktree prune` |

## 关键决策
- 单点派生入口仍是 `derive_repo_identity`；新增 `resolve_repo_identity` 只补「来源 + 错误码」，不改存量派生语义（零回归）。
- 硬校验分两层：路由前置拦空段（覆盖 405 语义），`_repo_token` 拦 bot-owner/含 `/`（覆盖 404 语义）。
- 404 熔断按 (provider:owner/repo) 进程内滑动窗口，阈值/窗口/冷却可经 `GRAPE_REPO_404_BREAKER_*` 调整。

## 测试
`tests/runtime/test_issue_4087_repo_identity.py`：三种畸形输入、身份来源、出站 400、路径 400、熔断、direct 根因断言。
