# Task: Issue #7014

- [ ] builder.py：扩充 unindexed 占位文案标记（覆盖 codegraph 1.6 实际输出）
- [ ] builder.py：`_codegraph_index_missing` + `_codegraph_degraded_reasons`（索引目录与文案双判、原因分类）
- [ ] builder.py：unindexed 分支置 `degraded=true` + `baseline_kind=placeholder` + `degraded_reasons`
- [ ] builder.py：其余降级分支写 reasons；正常/文档分支清空 reasons
- [ ] docs/openapi/02-repos.md：project-info 出参补 baseline_kind / degraded_reasons
- [ ] 新增 `tests/runtime/test_issue_7014_placeholder_degraded.py`（占位/正常/内容缺失/既有降级分支）
- [ ] 更新 `test_issue_6078_docs_baseline.py` 中占位场景的 baseline_kind 断言
- [ ] 运行 tests/runtime/test_project_info_builder.py、test_project_info_degraded.py、test_issue_6078_docs_baseline.py、新增用例
- [ ] 自审查 + 开源前置增量检查 → 建 PR → 评论 + A2A QA