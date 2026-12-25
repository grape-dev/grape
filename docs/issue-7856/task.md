# Tasks: Issue #7856

- [x] 新建 `src/kernel/agent_roles.py` 角色注册表与归一口径
- [x] `engine_select.node_matches_agent_role` 比较点归一
- [x] `insight/track/store.py` 别名表迁移至内核并保持旧枚举冻结
- [x] 新增 `tests/kernel/test_agent_roles.py` 覆盖双射、透传、org 场景与反查
- [x] 本地验证（测试、`py_compile`、架构检查）