# Issue #5211 任务拆解

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 契约测试先行（RED） | `tests/contracts/test_issue_5211_cancel_authz_contract.py` | 待办 |
| 2 | `cancel_issue_core` 判存/鉴权拆两段 | `src/domains/runtime/issue_cancel.py` | 待办 |
| 3 | 契约文档同步 403/404 语义 | `help/api/11-issues.md`、`routes/issues.py` 路由描述、`src/api/frontend/shell/openapi.json` | 待办 |
| 4 | 回归验证 | `pytest tests/contracts/test_issue_5211_cancel_authz_contract.py tests/runtime/test_tasks_lifecycle.py -q` | 待办 |
| 5 | 门禁 | `make lint`、`python3 scripts/check-arch.py`、`python3 scripts/check-openapi-endpoints.py` | 待办 |
| 6 | 交付 | 分支 `feat/issue-5211` + PR（base `arch-weekly-11-yaw`）+ Issue 评论 + A2A QA | 待办 |