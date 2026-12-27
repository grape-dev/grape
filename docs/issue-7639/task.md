# Tasks: Issue #7639

## Task 1: A — 终态与重置推迟前归档 `worktree.bundle`
- [x] `worktree_guard` 记录 worktree 字段并提供任务+工作区幂等归档入口。
- [x] `repogit` defer 路径先归档后登记；终态清理/不可核对返回前归档。
- [x] 测试：推送失败终态 bundle 可 verify；推迟重置 deferred 与 bundle 并存。

## Task 2: C — push/fetch stderr 落入 `task_messages.output`
- [x] `service` 关联 push/fetch 工具调用并把 stderr/结果写入 output。
- [x] 测试：push/fetch 失败 stderr 可在 task_messages.output 查到；普通工具不受影响。

## Task 3: B — 自愈重推与有界终态
- [x] 待复核无 PR 且存在 bundle：尝试一次 repush，成功后重查 PR。
- [x] 无 bundle 无 PR：计轮次，N 轮后终态并写可操作原因。
- [x] 测试：bundle repush 建分支且重复 already=true；N 轮终态落库。