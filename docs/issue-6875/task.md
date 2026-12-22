# Task: Issue #6875

- [x] M1 终态判定收敛：`TERMINAL_TASK_STATUSES` 取自 kernel 单一词表 + 非终态谓词把 NULL/空串/空白算作在飞
- [x] M2 保护白名单：未终态任务 cwd 判据接入僵尸 TTL / 巡检 / 删除函数；复用面按 `exclude_task_id` 排除自身且只认 dispatched/running
- [x] M3 删前归档闸门：巡检回收走 `reclaim_issue_workdir`（bundle + manifest + reset 记录），失败拒绝删除
- [x] M4 清理可追溯：`workspace_reclaim` 处置轨迹 + `bundle_path`/`archived_at` 日志
- [x] 回归测试：`tests/runtime/test_issue_6875_workspace_terminal_gate.py`（7 用例）
- [x] 门禁注册：套件进入 `.github/workflows/worktree-archive-regression.yml` 的 pytest 行
- [x] 既有测试回归（仅保留改动前既有的 2 处环境性失败，见 PR 说明）
- [x] 创建 PR #3838 并通知 QA
