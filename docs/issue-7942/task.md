# Issue #7942 任务拆解

## Task 1: 审计链路支持显式操作者类型

- 文件：`src/domains/mgmt/auth/audit.py`、`src/domains/mgmt/audit/bridge.py`
- 验收：`operator_type` 透传到 bridge，`Actor.type` 按显式值决定；未传时保持旧推导。

## Task 2: revoke 传递并审计操作者三字段

- 文件：`src/domains/authz/service.py`、`src/domains/authz/facade.py`、`src/api/authz_local.py`、`src/domains/authz/routes.py`、`src/api/authz_config.py`
- 验收：JWT 撤销记录真实用户；缺省 `unknown` + 告警；`detail` 含主体/包/作用域/组织及操作者三字段。

## Task 3: 内部撤销显式系统来源

- 文件：`src/domains/authz/membership_sync.py`、`src/domains/authz/vcs_role_sync.py`、`src/domains/mgmt/routes/orgs.py`
- 验收：同步/回滚撤销记录 `operator_type=system` 与 `system:<job>` 来源。

## Task 4: 回归测试

- 文件：`tests/authz/test_authz_revoke_operator_audit.py`
- 验收：JWT 撤销、系统撤销、未传操作者、grant/subject upsert 回归四类场景全通过。