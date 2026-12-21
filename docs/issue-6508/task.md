# Task: Issue #6508

- [x] 定位终态重置链路：`repogit.remove_issue_worktree_if_pushed` / `cleanup_issue_worktree`。
- [x] 新增 `defer_workspace_reset_if_in_flight`：复用 `workspace_in_flight`（排除当前任务、
      按 PR 工位限定），命中登记推迟并保留现场。
- [x] 终态入口与带 `task_id` 的清理入口前置守卫；巡检/`force` 语义不变。
- [x] 新增推迟记录 `*-reset-deferred.json`（可追溯 issue/worktree/原因/活跃会话/触发口径），
      重置成功后清除。
- [x] 测试 `tests/runtime/test_issue_6508_successor_guard.py`：活跃推迟、无活跃正常重置、
      successor 终态后自动执行并清记录、DB 未知 fail-closed。
- [x] 自审查（5 轴 + 开源前置增量检查）。