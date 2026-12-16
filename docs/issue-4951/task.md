# Tasks: Issue #4951

- [x] 新增 `extract_e2e_issue_nums` 解析平台 `e2e_issues`。
- [x] `create_pull` 计算关闭白名单 `_close_issues`，关联全集 `related` 保持不变。
- [x] 越界关联写入响应 `unexpected_related_issues` 并落日志。
- [x] GitCode 待关闭登记收敛到 `_close_issues`。
- [x] GitHub `Closes` 注入收敛到关闭集合。
- [x] 补充 `help/api/10-git-repos.md` 正文 `#N` 关联提示。
- [x] 新增 `tests/runtime/test_issue_4951_pr_related_scope.py`（告警 + 关闭白名单）。