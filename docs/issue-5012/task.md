# Task — Issue #5012

1. [x] 新增 `tests/api/test_feedback_mine_pagination.py`（RED：分页边界 + 降级分支字段 + OpenAPI 基数）
2. [x] `feedback.py::my_feedback` 改 1-based（Query/ OFFSET / description），异常分支补齐 `page`/`total_pages`
3. [x] `feedback.py::list_feedback` 显式标注 0-based 基数与合法范围 `0..max(1,ceil(total/size))-1`
4. [x] `MyFeedback.vue` / `MyFeedbackDetail.vue` 迁移为 1-based
5. [x] `help/api/17-feedback.md`、`src/api/frontend/shell/openapi.json` 契约与文档
6. [x] `CONTRACT_VERSION` 2.3.0 → 2.3.1a1，`--update-baseline` 冻结新基线，`breaking_changes` 登记 page 基数迁移
7. [x] 前端缓存棘轮：rebase 到 `weekly-13-sandbox`@3f2d2d85 后 `all-views.css?v=126`、`ALL_VIEWS=('126','2167c5d3cf19c884')`（合并态指纹重算）
8. [x] 回归：`pytest tests/api tests/mgmt/test_feedback_delete.py` 相关用例全绿（本次范围 114 passed）
9. [x] `make lint` 通过、`python3 scripts/check-arch.py` PASS、`python3 scripts/check-openapi-endpoints.py` OK
10. [x] 自审查（5 轴 + pre-pr 增量检查）→ 提交 → push → PR 评论 → A2A QA → tasks complete

> 注：`test_api_docs_sync.py`（3 例）/`test_api_routes.py`（repos/chat/skills/webhook 等）在 `weekly-13-sandbox` 基线本身即失败，与本改动无关（本 PR 未触及这些端点或其文档）。