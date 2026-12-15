# Issue #6615 — 方案设计

## 关联解析单点

`src/domains/runtime/vcs/issue_ref_filter.py`

- `extract_structured_pr_issue_nums(pr_detail)`：读取 `issues`、`inner_issue_nums`、
  `source_branch`/`head.ref` 的 `issue-N` 并取并集；正文/标题不读取。
- `extract_pr_issue_nums(pr_detail)`：结构化并集 + 标题 `#N`（Issue #728 上下文过滤），
  排除 PR 自身编号；正文不读取。
- `unique_linked_issue(pr_detail)`：唯一候选才返回编号，零个或多个返回 `None`
  （歧义 fail-closed）。
- `issues_center._pr_related_issue_nums`、405 回退与 `delivery_verify` 均委托上述解析，
  口径一致；待合入扫描/交付核验对仅靠分支 `issue-N` 或标题 `#N` 关联的 PR 也能匹配。

## 405 回退两条写路径

- 网关 `src/api/git_repo_api.create_pull_comment`：405 后 `GET /pulls/{n}` 用
  `unique_linked_issue` 解析唯一关联 Issue；无关联/多义/详情失败返回 422
  （`pr_comment_no_linked_issue` / `pr_comment_linked_issue_unresolved`），不再拼
  `/issues/{PR号}/comments`。
- 内部回帖 `src/domains/runtime/pipeline/event_pipeline._post_result_to_pr`：同一
  口径，解析不到唯一关联 Issue 时只记 WARNING、不写同号 Issue。

## 对账通知幂等

`src/domains/runtime/issues_center`：待合入对账去重键从 `(repo, PR)` 改为
`(repo, PR, Issue)`，同一 PR × Issue 连续巡检只留一条；`_pr_related_issue_nums`
不再读取正文 `#N`。

## 测试

- `tests/runtime/test_issue_754_pr_comment_fallback.py`：结构化回退、正文引用
  fail-closed、分支解析、多义 fail-closed、内部路径同口径。
- `tests/runtime/test_issue_6615_pr_lifecycle_linked_issue.py`：样本 PR #292 只关联
  #175、正文引用零关联、PR × Issue 幂等。