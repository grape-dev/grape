# Issue #3832 任务拆解

| # | 任务 | 产出 | 状态 |
|---|------|------|------|
| 1 | 建立下派权限判定收口 | `src/domains/mgmt/routes/org_guard.py` | 完成 |
| 2 | 批次创建者归属读取 | `get_dispatch_creator`（`src/domains/mgmt/org_dispatch.py`） | 完成 |
| 3 | shadow 对拍计数器 | `observe_authz_shadow` + `grape_org_dispatch_authz_shadow_total`（`src/kernel/org_metrics.py`） | 完成 |
| 4 | 路由接线 | `create`/`cancel`/`retry` 改由 guard 判定（`src/domains/mgmt/routes/org_dispatches.py`） | 完成 |
| 5 | 验收矩阵用例 | `tests/mgmt/test_issue_3832_dispatch_authz.py` | 完成 |
| 6 | 回归 | `python3 -m pytest tests/mgmt` | 完成 |
| 7 | 交付 | 分支推送 + PR + Issue 评论 + A2A 交 qa | 进行中 |