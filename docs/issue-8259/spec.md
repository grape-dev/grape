# Spec: Issue #8259

## Objective

解绑 GitCode 账号后，在另一个 Grape 账号重新绑定同一 GitCode 账号时，`/api/auth/transfer-bind` 应成功完成业务数据转移，不再返回 500「业务数据转移失败，请稍后重试」。

## Scope

- `src/domains/mgmt/auth/grape_account_db.py::transfer_business_data` 逐表转移、唯一约束冲突去重、失败日志。
- `src/domains/mgmt/routes/grape_auth.py::transfer_bind` 事务边界与失败回滚顺序。
- 运行时业务数据服务 `RuntimeServiceLocal.transfer_user_business_data` 事务原子性与唯一约束冲突处理。

## Acceptance Criteria

- [ ] 解绑后新账号重新绑定同一 GitCode 账号成功。
- [ ] 目标账号已有同类记录时，按唯一键合并去重，不重复、不丢失目标账号数据。
- [ ] 运行数据转移失败时 mgmt 表与 runtime 表均回滚，无半转移残留。
- [ ] 转移幂等，失败后可用同一票据重试。
- [ ] 相关测试通过。