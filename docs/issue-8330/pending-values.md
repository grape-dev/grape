# Issue #8330 待决策数值（pending-values）

登记来源：PR #5160 复审（QA / 架构守护 B2 Critical）——`executor.py` 新增引擎退出诊断截断长度、
状态库探测上限与探测超时均为五源未成立数值，已改为环境变量可覆盖并在此登记 `<undecided>`；
取得实测数据后回填本表与代码注释，并移除 `<undecided>` 占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 / 常量 | 位置 | 当前默认值 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GRAPE_ENGINE_DIAG_TAIL_CHARS` / `ENGINE_DIAG_TAIL_CHARS` | `src/domains/runtime/agents/executor.py` | `800` | `<undecided>` | 崩溃现场 stderr 尾部所需诊断长度分布实测 |
| `GRAPE_ENGINE_DIAG_STDOUT_TAIL_CHARS` / `ENGINE_DIAG_STDOUT_TAIL_CHARS` | `src/domains/runtime/agents/executor.py` | `500` | `<undecided>` | 崩溃现场 stdout 尾部所需诊断长度分布实测 |
| `GRAPE_ENGINE_DIAG_TOOL_INPUT_CHARS` / `ENGINE_DIAG_TOOL_INPUT_CHARS` | `src/domains/runtime/agents/executor.py` | `300` | `<undecided>` | 最近工具调用输入诊断所需长度实测 |
| `GRAPE_ENGINE_DIAG_TOOL_NAME_CHARS` / `ENGINE_DIAG_TOOL_NAME_CHARS` | `src/domains/runtime/agents/executor.py` | `80` | `<undecided>` | 最近工具调用名称诊断所需长度实测 |
| `GRAPE_ENGINE_DIAG_ERROR_CHARS` / `ENGINE_DIAG_ERROR_CHARS` | `src/domains/runtime/agents/executor.py` | `300` | `<undecided>` | 诊断错误文本展示字段长度约束或实际错误文本长度实测 |
| `GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES` | `src/domains/runtime/agents/executor.py::_opencode_state_probe_max_bytes` | `33554432`（32MiB） | `<undecided>` | opencode 状态库大小分布与探测耗时实测 |
| `GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS` | `src/domains/runtime/agents/executor.py::_opencode_state_probe_timeout` | `1.0` | `<undecided>` | 各部署盘型下状态库轻量探测时延实测 |
