# Issue #7223 Tasks
- [x] 新增 `issues review-points` 端点与 `register_issue_review_points` 快照写入。
- [x] `pending-review` owner 越权结构化 403（review_owner_mismatch + owner + suggested_actions），零 issue 写入。
- [x] 登记/拒绝双路径 `review_point` 事件与飞书通知。
- [x] `review_point.references` 非在位读回登记内容。
- [x] OpenAPI 契约、session-only 登记、帮助文本同步。
- [x] 权限矩阵回归测试。
