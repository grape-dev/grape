# Plan: Issue #4951

## 实现路径

1. `src/domains/runtime/vcs/issue_ref_filter.py`
   - 新增 `extract_e2e_issue_nums`，兼容平台 `e2e_issues` 的 dict/字符串/裸值形态。
   - 复用既有 `extract_declarative_issue_nums` 作为正文关闭白名单。
2. `src/api/git_repo_api.py::create_pull`
   - 保留 `related` 作为关联全集（含正文提取，Issue #728 语义不变）。
   - 新增 `_close_issues`：显式 `related_issue_nums`，否则正文声明式引用。
   - 上游 `e2e_issues` 超出请求范围时写响应 `unexpected_related_issues` 并告警。
   - GitCode 待关闭登记使用 `_close_issues`；GitHub 通过 ctx `close_issue_nums` 传关闭集合。
3. `src/domains/runtime/vcs/providers/github.py`
   - `_gh_close_body` 用 `ctx["close_issue_nums"]` 生成 `Closes`，`Related to` 仍覆盖关联全集。
4. `help/api/10-git-repos.md` 补充文档。

## 兼容性

- 未显式关联且 `auto_close_issues=True`、正文 `Closes #N`：行为不变。
- 后端未回传 `e2e_issues`：不加告警字段，响应形态不变。
- provider 直接单测调用 `translate_inbound` 无 ctx 时，回退到 `related_issue_nums`。