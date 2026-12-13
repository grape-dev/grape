# Issue #6615 — 任务拆解

- [x] 结构化 PR→Issue 解析助手（`issue_ref_filter`）。
- [x] 网关 405 回退改为唯一结构化关联 Issue，无关联/多义 422。
- [x] 内部 `_post_result_to_pr` 405 回退同口径。
- [x] 待合入对账去重键改为 PR × Issue；关联匹配不读正文。
- [x] 关联解析单点：`_pr_related_issue_nums` 委托 `issue_ref_filter`，补齐源分支信号。
- [x] 回归用例：样本 #292、正文引用、分支解析、多义、幂等。- [x] 回归 fixture 对齐新口径：`test_issue_4440` 改用结构化 `issues` 关联，`test_issue_1211` 无关用例改用非 `issue-N` 分支。
- [x] 共享解析器：待合入扫描 / 405 回退 / `delivery_verify` 统一走 `extract_pr_issue_nums`（结构化并集 + 标题 `#N`，排除 PR 自身编号）。
- [ ] 备注：`tests/test_issue_1211_pr_pending_merge.py` 仍有 5 条基线腐化用例（`auto_finalize_issue_on_last_node` 已移除、`review-pass target=done` 已禁用为 400），在基线 `weekly-mys` 上同样失败，非本 PR 引入，未纳入本次改动范围。
