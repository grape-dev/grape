# Task: Issue #8216 — 技能详情按名称/仓库作用域解析与可行动错误

## Task 1: 详情名称解析回退绑定仓库

- [x] `get_skill_detail_by_id` 缺省 `repo` 时使用 `bound_repo_key(user)`
- [x] 显式 `repo` 保持优先，跨仓同名不误命中
- [x] 恢复空值哨兵 400 拦截

## Task 2: 可行动 404 与回归用例

- [x] 名称解析失败 404 文案包含 `--repo <owner/repo>` 与数字 `skill_id` 指引
- [x] 新增绑定仓库按名命中、跨仓隔离、显式 repo 优先、无绑定仓库与失败文案用例
- [x] 更新哨兵用例的 404 文案断言
