# Task Breakdown: Issue #3424

| # | 任务 | 文件 | 提交 |
|---|------|------|------|
| 1 | 红：敏感名分类 / 文件 0600 与回读 / ignore 模式 / 写失败 fallback | tests/runtime/test_issue_3424_task_env_file.py | test(#3424) |
| 2 | 绿：任务级 env 文件通道核心模块 | src/domains/runtime/engine/task_env_file.py | feat(#3424) |
| 3 | 红：prepare_env 生成任务级 env 文件（cwd / 0600 / exclude / 零回归） | tests/runtime/test_issue_3424_task_env_file.py | test(#3424) |
| 4 | 绿：aishell_acp.prepare_env 接 task_env 通道 | src/domains/runtime/agents/aishell_acp.py | feat(#3424) |
| 5 | 红：executor 接线（env_extra 剔除 → 文件；finally 清理） | tests/runtime/test_issue_3424_task_env_file.py | test(#3424) |
| 6 | 绿：executor 下发侧接线 + 清理 | src/domains/runtime/agents/executor.py | feat(#3424) |
| 7 | 文档：Spec / Plan / Task + 读取约定 | docs/issue-3424/*.md | docs(#3424) |
| 8 | 自审查 + 建 PR + Issue 评论 + A2A QA | — | — |