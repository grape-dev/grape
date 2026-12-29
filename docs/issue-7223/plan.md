# Issue #7223 Plan

## 落点
- `src/domains/runtime/routes/issues.py`：新增 `POST /api/issues/{issue_id}/review-points`；`_session_devops_issue` 的 owner 门禁改为结构化 403；登记/拒绝事件与通知辅助函数。
- `src/domains/runtime/issues_center.py`：`register_issue_review_points` 只刷新审核点快照，不迁移状态。
- `src/domains/runtime/routes/issues.py::_review_point_readonly`：`review_point.references` 在非 pending_review 状态也读回最近登记内容（优先 references，缺省 review_points）。
- 契约：`src/api/openapi.py` 登记 session-only operation；OpenAPI 基线/静态副本重生成。
- 文档：`help/api/11-issues.md`。

## 关键决策
- 新增端点而非放宽 `pending-review` 的 owner 校验：决策语义不被越权，登记与决策解耦。
- 复用 `issue.review_points`/`issue.review_refs` 快照，不新建表；历史由 `review_point` 事件留证。
- 审查参与方白名单 = qa/sre/issue/coding：vod 是编排角色，不参与审查判据。

## 风险
- 白名单过宽 → 限审查参与方 + 非终态 + 事件留痕。
- 飞书失败 → 事件已落库；通知 best-effort 仅告警。
