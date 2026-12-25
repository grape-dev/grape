# Tasks: Issue #7965

- [ ] 扩展 `tests/kernel/test_agent_roles.py`，新增快照 / 总数 / 清零 / 结构化日志与不计数用例
- [ ] 新增 `tests/insight/test_health_agent_roles.py` 覆盖 `/api/health` 两字段
- [ ] `src/kernel/agent_roles.py` 新增可观测出口与 JSON 行日志
- [ ] `src/domains/insight/routes/health.py` 挂载两字段
- [ ] 本地验证（测试、`py_compile`、架构检查）