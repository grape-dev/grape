# Plan — Issue #5012

## 1. 接口层
`src/domains/mgmt/routes/feedback.py`
- `my_feedback()`：`page: int = Query(1, ge=1, description="页码，从 1 开始（1-based），合法范围 1..total_pages")`；
  SQL OFFSET 改为 `(page - 1) * size`；返回体 `page` 回显请求页（1-based）；`total_pages` 保持 `max(1, ceil(total/size))`。
  端点 `description` 增加 "Pagination is 1-based: page starts at 1; valid range 1..total_pages."
- `feedback_list()`：保留 `page=Query(0, ge=0)`，Query description 与端点 description 显式写明 0-based 与合法范围（管理端点、不进公开契约，外部管理台未同仓维护，避免静默改口径）。

## 2. 前端（同仓 0-based 调用方）
- `MyFeedback.vue`：`page` ref 0 → 1；分页按钮边界改为 `page <= 1` / `page >= totalPages`；显示 `{{ page }}/{{ totalPages }}`。
- `MyFeedbackDetail.vue`：`/feedback/mine?page=0&size=100` → `page=1`。

## 3. 契约/文档
- `help/api/17-feedback.md`：CLI 行 `[--page 1]`、Query 行标注 1-based 与 `total_pages` 合法范围。
- `src/api/frontend/shell/openapi.json`：`/api/feedback/mine` page 参数 default 1、minimum 1、补 description。
- `src/api/contract_versioning.py`：`CONTRACT_VERSION` 由 `2.3.0` 递进 `2.3.1a1`——`page=0` 由「返回首页」变 422 属公开契约语义变更，按 CONTRIBUTING §9.1「bump 版本与刷新基线必须在同一次发布构建里完成」执行（`PRODUCTION_VERSION` 仍 2.3.0，`contracts/released/` 只在转正发布时冻结正式版）。
- `help/api/openapi-baseline.json` + `contracts/openapi_baseline.json`：`--update-baseline` 刷新（change_reason 留痕），冻结 2.3.1a1 基线快照。
- `contracts/required_operations.json`：`breaking_changes` 段登记 `feedback_mine` 的 page 基数迁移（version=2.3.1a1），经契约根 `x-changelog.breaking` 透出给 CLI。

## 4. 测试（先红后绿）
`tests/api/test_feedback_mine_pagination.py`
- 220 条本人 feedback（created_at 单调），size=100：page1/2/3 的条数、首末 id、items[0] 为最新；page=4 空。
- `total_pages == 3` 且 `page` 回显请求值。
- page=0、page=-1 → 422。
- OpenAPI：`page` default/minimum == 1，description 含 1-based；端点 description 含 `1..total_pages`。
- `feedback/list` 仍 0-based（page=0 可用、page 回显 0、description 含 `0-based`）。

## 5. 门禁
`make lint`；相关用例：`pytest tests/api/test_feedback_mine_pagination.py tests/api/test_feedback_openapi.py tests/mgmt/test_feedback_delete.py tests/api/test_openapi.py tests/api/test_check_openapi_endpoints.py -q`。