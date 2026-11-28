# Task — Issue #5012

1. [ ] 新增 `tests/api/test_feedback_mine_pagination.py`（RED：分页边界 + OpenAPI 基数）
2. [ ] `feedback.py::my_feedback` 改 1-based（Query/ OFFSET / description）
3. [ ] `feedback.py::list_feedback` 显式标注 0-based 基数与合法范围
4. [ ] `MyFeedback.vue` / `MyFeedbackDetail.vue` 迁移为 1-based
5. [ ] `help/api/17-feedback.md`、`src/api/frontend/shell/openapi.json` 契约与文档
6. [ ] 回归：`pytest tests/api ... tests/mgmt ...` 全绿
7. [ ] `make lint` 通过
8. [ ] 自审查（5 轴 + pre-pr 增量检查）→ 提交 → push → 建 PR → Issue 评论 → A2A QA → tasks complete