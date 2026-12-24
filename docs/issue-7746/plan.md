# Issue #7746 Plan

1. `cleanup._active_issue_sessions_full` 保留 PR 维度会话键；`repogit._active_workspace_sessions` 以兼容 3 元组集合 + `pr_keys` 提供精确 PR 活跃判定。
2. `patrol_workspaces` 抽出单工位判定 `_scan_workspace`，遍历 issue 级与 `pr-<pr>` 子目录；传入 `pr_number` 复用 `workspace_in_flight`、租约/标记/脏检查/快照与删除流程。
3. 归属标记核对 issue/agent；以 marker 记录的工作区 HEAD 判断是否有独有提交；归档标签含 PR 维度避免同名覆盖。
4. 回收后清理空 `pr-<pr>` 目录与空 issue 目录壳，沿用延迟重置记录清理。
5. `tests/runtime/test_issue_7746_patrol_pr_workspaces.py` 用真实本地 git worktree 覆盖回收/保留/逐 PR 活跃隔离/无标记目录/独有提交/空壳清理。
