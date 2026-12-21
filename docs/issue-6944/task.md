# Task: Issue #6944

- [x] 分析 `resolve_pr_issue_id` / `resolve_issue_id` / `_inject_issue_pr_env` 当前回退链
- [x] 实现 `_linked_issue_candidates` / `_sole_linked_issue`
- [x] 重写 `resolve_pr_issue_id` 证据链与 WARNING
- [x] 删除 `resolve_issue_id` 的 `issues` 列表兜底
- [x] 收口 `_inject_issue_pr_env` 无关联置空语义
- [x] 更新既有用例 + 新增 5 类覆盖
- [x] 本地全量相关测试通过
- [x] 自审查 + 开源前置检查
- [x] 建 PR、Issue 评论、A2A QA