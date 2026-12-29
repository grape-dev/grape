# Tasks: Issue #8259

- [x] Task: `transfer_business_data` 支持 `user_credentials`/`scene_likes`/`skill_likes` 唯一约束去重与逐表失败日志
  - Acceptance: 冲突时目标账号数据保留，原账号独有数据迁移，重复调用幂等
  - Verify: `tests/mgmt/test_transfer_business_data.py`
  - Files: `src/domains/mgmt/auth/grape_account_db.py`
- [x] Task: `/api/auth/transfer-bind` 调整事务顺序，业务数据转移失败时回滚身份转移并保留票据
  - Acceptance: 失败返回 500 且 rollback 调用、commit 未调用
  - Verify: `tests/mgmt/test_transfer_business_data.py::TestTransferBindRouteOrdering`
  - Files: `src/domains/mgmt/routes/grape_auth.py`
- [x] Task: runtime 业务数据转移事务化并处理唯一约束冲突
  - Acceptance: 表失败时四表全部回滚；冲突合并成功；重试幂等
  - Verify: `tests/mgmt/test_transfer_business_data.py::TestRuntimeTransferUserBusinessData`
  - Files: `src/domains/contracts/local/runtime_local.py`