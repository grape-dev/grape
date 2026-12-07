# Issue #4963 任务拆解与完成情况

| 任务 | 内容 | 状态 |
|------|------|------|
| T1 | 定位 pre-push branch-guard 获取 kernel port `pipeline` 调用点与 fail-closed 抛出位置 | 完成（`acquire_branch_lease` / `_unverified_lease` / `hook_main`） |
| T2 | 依赖故障判定与原因码枚举，区分 infra 故障与 lease 校验失败 | 完成（`REASON_CODE_*` / `FAULT_CLASS_*`） |
| T3 | 结构化错误输出含恢复指令与安全前提 | 完成（`_unverified_message`） |
| T4 | 受控降级默认 fail-closed，安全前提下放行并审计 | 完成（`_degraded_allow_safety` / `_audit_degraded_allow`） |
| T5 | 单元/集成测试覆盖端口未绑定与降级安全前提 | 完成（新增测试文件 + 更新 #4218 用例） |
