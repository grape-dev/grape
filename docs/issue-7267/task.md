# Task: Issue #7267

- [x] 定位 PR 打开事件 Issue 绑定的解析链（`resolve_pr_issue_id` / `_resolve_pre_issue_id`）。
- [x] 结构化关联优先解析（`inner_issue_nums` / `close_related_issue` 关系 / closing、linked 列表）。
- [x] 多候选 fail-closed，正文任意 `#N` 不参与绑定。
- [x] 无结构化关联显式降级：`ISSUE_NUMBER` 置空 + `ISSUE_LINK_MISSING_REASON` + 降级日志。
- [x] 新增回归测试 `tests/runtime/test_issue_7267_pr_opened_structured_link.py`，含
      `run_pipeline` 端到端用例：无关联时不进 issue 场景/工作区 + 降级日志，
      多候选日志记 `reason=multiple_candidates`。
- [x] 既有相关测试通过。