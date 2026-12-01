# Spec — Issue #5012 feedback mine 分页基数统一为 1-based

## 目标
`GET /api/feedback/mine`（CLI `grape feedback mine`）分页契约为 **1-based**：`page` 合法范围收敛为 `1..total_pages`，与 `total_pages` 语义一致；按 1..total_pages 遍历不再整页漏掉最新 feedback。

## 现状（缺陷）
- `src/domains/mgmt/routes/feedback.py::my_feedback()`：`page=Query(0, ge=0)`，OFFSET 为 `page*size`，同时返回 `page`(0-based) 与 `total_pages`(页数)。`total_pages=3` 时可用页是 0/1/2，按 1..3 遍历会错过 page 0 的最新一页，且无告警。
- 同仓 `issues list` / `pulls list` / `git-repo branches` 等均为 1-based，口径分裂。
- CLI help、OpenAPI `page` 参数无基数说明（`parameter page`）。

## 改动范围
1. `my_feedback()`：`page=Query(1, ge=1, description=...)`，OFFSET `(page-1)*size`；`total_pages` 保持页数语义；端点 description 标注 1-based 与合法范围 `1..total_pages`。
2. `feedback_list()`（admin，管理台专用）保持 0-based，但在 Query/端点 description 中**显式标注 0-based 与合法范围 `0..max(1,ceil(total/size))-1`**（管理端点不进公开契约，避免未同仓维护的管理台被静默改口径）。
3. 调用方迁移：`src/api/frontend/app/src/views/MyFeedback.vue`（内部 page 由 0 起改 1 起）、`MyFeedbackDetail.vue`（`page=0` → `page=1`）。
4. 文档：`help/api/17-feedback.md` 的 CLI 行/参数行标注 1-based，示例 `--page 1`；`src/api/frontend/shell/openapi.json` 的 `feedback_mine` page 参数同步（default 1 / minimum 1 / description）。
5. 契约版本：`CONTRACT_VERSION` 2.3.0 → **2.3.1a1**（`page=0` 由返回首页变 422 = 公开契约语义/破坏性变更），并刷新 `help/api/openapi-baseline.json` 冻结新基线；`contracts/required_operations.json::breaking_changes` 登记迁移说明。
6. 测试：`tests/api/test_feedback_mine_pagination.py` 覆盖首页/次页/末页/越界/page=0 422/total_pages 一致/OpenAPI 基数标注；并锁定 `feedback/list` 仍 0-based。

## 验收标准
- [x] size=100,total=220：page=1 最新 100 条（items[0] 为全库最新），page=2 次新 100 条，page=3 剩余 20 条，page=4 空且不越界读取；total_pages=3，合法范围 1..3。
- [x] page=0 / page=-1 → 422。
- [x] OpenAPI `page` 参数 minimum=1、default=1、description 说明 1-based；CLI 文档示例 `--page 1`。
- [x] 契约版本递进 `2.3.1a1` 且基线快照冻结，`test_contract_version_guard.py` 绿。
- [x] 现有测试通过、`make lint` 通过。

## 不做（Out of Scope）
- `feedback submit` / `upload` / `context` / `delete` 等非列表能力。
- `feedback_list` 改为 1-based（本次显式标注 0-based，待管理台同批迁移后另行统一）。