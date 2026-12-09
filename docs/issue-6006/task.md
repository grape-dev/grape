# Task: Issue #6006 — 实现任务拆解

| # | 任务 | 文件 | 完成判据 | 状态 |
|---|------|------|---------|------|
| T1 | 失败层值域与纯函数归因 | `src/kernel/credential_errors.py` | `classify_failure_layer` 三档可区分；`auth_failure_fields` 产出 layer/recovery | done |
| T2 | 回帖身份路径 B 守卫 | `src/kernel/token_resolver.py` | 路径 B 无 rc 行返回空；路径 B + rc 行返回 rc bot；路径 A 不变 | done |
| T3 | git-repo 401/403 失败层 | `src/api/git_repo_api.py` | `_vcs_req` detail 含 failure_layer/recovery；error_code 不变 | done |
| T4 | 作用域/治理拒绝失败层 | `src/api/git_repo_api.py`, `src/api/session_repo_scope.py` | 两类 403 均带 `repo_scope` | done |
| T5 | git 代理 403 可归因 | `src/api/git_proxy.py` | 401/403 透传带 `x-grape-failure-layer`，body 原样 | done |
| T6 | 回归用例 | `tests/api/test_issue_6006_vcs_403_failure_layer.py`, `tests/kernel/test_issue_6006_bot_identity_path_b.py` | 新用例全绿 | done |
| T7 | 门禁 | — | make lint / check-arch / standards_check / replay_check 通过 | done |
| T8 | 交接 | — | PR + Issue 评论 + A2A qa | done |
| T9 | 复审修复：通用 403 状态词归层 | `src/kernel/credential_errors.py` | `Forbidden`/`403 Forbidden` 归 `token_resolve`，与 repo_scope「未到达上游」定义一致；401 通道档先于短路、docstring 顺序对齐 | done |