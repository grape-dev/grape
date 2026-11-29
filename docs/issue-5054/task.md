# Issue #5054 任务拆解

| # | 任务 | 落点 | 状态 |
|---|------|------|------|
| T1 | 尾部回读 + 结构化结果 helper | `src/domains/runtime/engine/resource_stack.py` | done |
| T2 | TaskResourceStack 输出登记/回读接口 | `src/domains/runtime/engine/resource_stack.py` | done |
| T3 | ACP 工具输出装饰 hook（默认 no-op） | `src/domains/runtime/agents/acp_client.py` | done |
| T4 | hwcloud 进程快照解析 + 尾部回显 + 结构化字段 | `src/domains/runtime/agents/hwcloud_acp.py` | done |
| T5 | 配置项（N / no-wrap）与 done.process_results | `src/domains/runtime/agents/hwcloud_acp.py` | done |
| T6 | 单测覆盖（回显/结构化/透传/降级） | `tests/runtime/test_issue_5054_long_command_output.py` | done |
| T7 | CLI `--no-wrap` 参数剥离（跨仓） | `grape-dev/grape-cli` | out of repo |