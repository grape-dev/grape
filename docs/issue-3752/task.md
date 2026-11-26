# Task：Issue #3752 任务拆解

| # | 任务 | 文件 | 验收 |
|---|------|------|------|
| T1 | 归属判定 API：`_normalize_repo_identity` / `workspace_path_identity` / `git_origin_identity` / `repo_binding_status` | `repogit.py` | 单测：目标仓内 ok；工作区布局外仓 → actual 取到；origin URL 取证；无证据放行 |
| T2 | 阻断 API + 文案：`repo_binding_message` / `repo_session_mismatch_block` | `repogit.py` | 单测：非 git agent noop；不一致返回 `_error/_started`，文案含期望仓/实际仓/cwd |
| T3 | cwd 派生 API：`resolve_task_cwd` | `repogit.py` | 单测：task 有 cwd 用之；缺 cwd → `issue_worktree`；非 git → `process` |
| T4 | `inject_git_write_context` 注入 | `repogit.py` | 单测：不一致 → `GRAPE_GIT_REPO_MISMATCH*`，无 `GRAPE_GIT_READONLY`；一致 → 原行为不变 |
| T5 | worker 入口：cwd 派生 + 建树门禁 + cwd 收敛 + 守卫 | `agent.py` | 源级断言：建树门禁不含 `issue_session_id`；守卫调用存在 |
| T6 | direct 入口：建树门禁 + 守卫 | `direct_executor.py` | 源级断言同上 |
| T7 | 回归用例 | `tests/runtime/test_issue_3752_session_repo_binding.py` | 覆盖 T1–T6 + 跨仓派发（目标仓 ≠ 会话初始仓）场景 |
| T8 | CI 门禁接入 | `.github/workflows/lint.yml` | 新套件与既有 worktree 套件同 job 执行 |

## 执行顺序

T1 → T2 → T3 → T4（RED/GREEN：先写用例再实现）→ T5 → T6 → T7 补齐 → T8 → 全量回归（`make lint`、`scripts/check-arch.py`）。

## 完成判据

- 新增套件全绿，既有 `test_repogit.py` / `test_issue_2245_git_writable.py` /
  `test_issue_3482_workspace_order.py` / `test_issue_2514_workspace_binding.py` 不回归
- `make lint` 与 `python3 scripts/check-arch.py` 通过
- PR 创建并在 Issue #3752 评论告知，A2A 交办 QA 审查