# Issue #7942 实施方案

1. 操作者来源：API revoke 分支从已认证 JWT 用户取 `operator_id`（id 优先，回落 username），`operator_type=user`、`operator_source=jwt`；内部同步/回滚撤销显式传 `system` 与 `system:<job>` 来源。
2. 服务层：`revoke()` 增加操作者三参数，缺省 `operator_id` 记 `unknown` 并 WARNING，不冒充 `system`；`_audit_change` 将 `operator_id`/`operator_type`/`operator_source` 写入 `detail`，显式 `operator_type` 时用操作者填 `user_id`（system 为 0）并透传 `operator_type`。
3. 审计转发：`log_audit`/`legacy_log_audit` 支持 `operator_type`，bridge 的 `Actor.type` 优先取显式 `operator_type`，未声明时按 `actor_id` 推导。
4. 测试：端到端覆盖 JWT 撤销、系统撤销、未传操作者、grant/subject upsert 回归。