# Plan: Issue #2136

## 模块改动
| 文件 | 改动 |
|------|------|
| `src/domains/runtime/engine/repogit.py` | 新增 `workspace_baseline_state` / `ensure_workspace_baseline_materialized` / `workspace_submodule_strategy` / `apply_workspace_submodule_strategy` / `workspace_identity` / `read_workspace_identity`；`_write_workspace_marker` 落身份；`_ensure_issue_worktree_impl` 在建树后强制基线一致 + submodule 决策 + 身份 |
| `src/domains/runtime/engine/direct_executor.py` | direct 路径把工作区身份并入任务开始事件 payload |
| `src/domains/runtime/engine/agent.py` | worker 路径经 `task_start` 携带身份（首个事件/收尾补投兜底） |
| `src/domains/runtime/engine/client.py` | `task_start` 可携带 `workspace_identity`（单一投递路径） |
| `src/domains/runtime/routes/runtime.py` | `/start` 接收身份 body 并并入任务开始事件 payload |

## 关键决策
- 「陈旧」= `origin/<base>` 不是 HEAD 祖先且 ahead==0；有本地提交交由既有 preserve+rebase。
- submodule 默认 `empty`：与新 worktree 默认不初始化一致，直接消除旧内容泄漏；显式 `init` 可选。
- 只读 gitdir 不做写操作（沿用 #2245），标注 `readonly_degraded`。
- 身份是审计字段，写入失败只告警不阻断任务主链路。

## 验证
- 新增 `tests/runtime/test_issue_2136_workspace_baseline_identity.py`（22 用例）。
- 回归：`test_issue_2514_workspace_binding`、`test_worktree_reuse_ahead_guard`、
  `test_issue_3482_workspace_order`、`test_issue_2245_git_writable`。
- `make lint`、`python3 scripts/check-arch.py` 通过。