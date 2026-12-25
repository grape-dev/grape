# Issue #7942 — authz_revoke 审计记录真实操作者

## 目标

`POST /api/authz/bindings`（`op=revoke`）与内部撤销链路写入的 `authz_revoke` 审计，记录真实发起操作人（operator_id / user_id / actor_type）与来源，可还原“谁撤销了对谁的哪个 bundle@scope”。

## 范围

### In Scope

- `src/api/authz_config.py`：revoke 分支与 API Key 权限撤销分支传当前 JWT 操作者（对齐 grant 的 `granted_by`）。
- `src/domains/authz/service.py`：`revoke()` 增加 `operator_id`/`operator_type`/`operator_source`；缺省记 `unknown` 并告警，不冒充 `system`；`_audit_change` 按显式操作者字段填写 `user_id`/`operator_id`/`operator_type` 并把三字段写入 `detail`。
- `src/domains/authz/facade.py`、`src/api/authz_local.py`、`src/domains/authz/routes.py`：透传操作者参数。
- `src/domains/authz/membership_sync.py`、`src/domains/authz/vcs_role_sync.py`、`src/domains/mgmt/routes/orgs.py`：内部同步/回滚撤销显式标注系统来源。
- `src/domains/mgmt/auth/audit.py` + `src/domains/mgmt/audit/bridge.py`：支持显式 `operator_type`，决定 `Actor.type`。

### Out of Scope

- 授权判定逻辑、`LAST_OWNER_PROTECTED` 语义、#7916 前端入口。

## 验收标准

- [x] JWT 调用 revoke 后审计记录该用户 id/username，非 `system`/`0`；`actor_id`、`user_id`、`detail.operator_id` 一致。
- [x] 内部系统 revoke 显式记录系统来源且 `actor_type=system`。
- [x] `detail` 含 subject/bundle/scope/org_id/operator_id/operator_type/operator_source。
- [x] 未传 operator_id 时记 `unknown` 并告警，不冒充 `system`。
- [x] grant、subject upsert 等审计不回归，现有测试通过。