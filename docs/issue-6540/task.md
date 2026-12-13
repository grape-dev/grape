# Task Breakdown: Issue #6540

- [x] `a2a_dispatch_idempotency`：新增整改语义标记与 `detect_comment_only_rectification`。
- [x] `webhook`：（结构化入参）`_qa_review_same_head_force_guide` 生成 force 指引并写入拒绝响应。
- [x] `qa_review_dispatch_guard`：同 head 命中时整改语境放行并记录来源。
- [x] `qa_review_gate_markers`：输出 `_qa_review_rectification_source` 审计标记。
- [x] `webhook` QA 复审拒绝响应：附 `force` 对象与自动放行写法。
- [x] 新增 `tests/runtime/test_issue_6540_qa_same_head_rectification.py`。
- [x] `docs/openapi/12-a2a.md` 说明行为变更与 force 边界。
- [x] 回归：qa 复审/verdict 门禁与 A2A 响应契约测试通过。