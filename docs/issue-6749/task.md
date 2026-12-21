# Tasks: Issue #6749

- [x] `qa_verdict_dispatch_guard._normalize_pr` 复用 `normalize_pr_number` 归一 PR 号
- [x] `_evaluate_coding_dispatch_impl` 无 PR 早退：`action=allow` + `skipped=no_pr` + 日志
- [x] `latest_qa_verdict` 无 PR 早退留痕，查询透传 issue 维度并回传 issue/created_at
- [x] `event_store.find_latest_qa_event_by_pr`：PR 缺失返回 `{}`、新增 `issue_number` 过滤
- [x] webhook：coding 无 PR 也进入守卫；拒绝 extra/detail 与日志补 verdict issue/时间
- [x] 新增 `tests/runtime/test_issue_6749_qa_verdict_no_pr.py`
- [x] 运行同域 pytest、自审查与敏感信息增量扫描
