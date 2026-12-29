# Issue #8330 待决策数值（pending-values）

登记来源：PR #5160 复审 / PR #5206 复盘（QA / 架构守护 B2 Critical）——`executor.py`
新增引擎退出诊断截断长度、状态库探测上限与探测超时均为五源未成立数值。按 PR #5206
B2 整改口径，代码不再提供具体数值默认值：取得实测数据前，未配置（或非法配置）对应
环境变量即**不启用该行为**，而不是使用未验证默认值。取得实测数据后回填本表与代码
注释，并移除 `<undecided>` 占位。

五源（项目实测 / 厂商默认值 / 标准·RFC / 明确业务要求 / 经验值+复核条件）不成立时，
数值必须登记为 `<undecided>`，不得写成最终值；改值前先补测量。

## 待决策数值

| 环境变量 / 常量 | 位置 | 未配置时行为 | 状态 | 缺的证据 |
|---|---|---|---|---|
| `GRAPE_ENGINE_DIAG_TAIL_CHARS` / `ENGINE_DIAG_TAIL_CHARS` | `src/domains/runtime/agents/executor.py` | `None`：不截断 stderr 尾部（完整保留；日志体积风险见下） | `<undecided>` | 崩溃现场 stderr 尾部所需诊断长度分布实测 |
| `GRAPE_ENGINE_DIAG_STDOUT_TAIL_CHARS` / `ENGINE_DIAG_STDOUT_TAIL_CHARS` | `src/domains/runtime/agents/executor.py` | `None`：不截断 stdout 尾部（完整保留） | `<undecided>` | 崩溃现场 stdout 尾部所需诊断长度分布实测 |
| `GRAPE_ENGINE_DIAG_TOOL_INPUT_CHARS` / `ENGINE_DIAG_TOOL_INPUT_CHARS` | `src/domains/runtime/agents/executor.py` | `None`：不截断最近工具调用输入 | `<undecided>` | 最近工具调用输入诊断所需长度实测 |
| `GRAPE_ENGINE_DIAG_TOOL_NAME_CHARS` / `ENGINE_DIAG_TOOL_NAME_CHARS` | `src/domains/runtime/agents/executor.py` | `None`：不截断最近工具调用名称 | `<undecided>` | 最近工具调用名称诊断所需长度实测 |
| `GRAPE_ENGINE_DIAG_ERROR_CHARS` / `ENGINE_DIAG_ERROR_CHARS` | `src/domains/runtime/agents/executor.py` | `None`：不截断诊断错误文本 | `<undecided>` | 诊断错误文本展示字段长度约束或实际错误文本长度实测 |
| `GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES` | `src/domains/runtime/agents/executor.py::_opencode_state_probe_max_bytes` | `None`：跳过 opencode 状态库探测（返回 `{"skipped": "unconfigured"}` 并记 debug 日志） | `<undecided>` | opencode 状态库大小分布与探测耗时实测 |
| `GRAPE_OPENCODE_STATE_PROBE_TIMEOUT_SECONDS` | `src/domains/runtime/agents/executor.py::_opencode_state_probe_timeout` | `None`：`sqlite3.connect` 不传 `timeout`（沿用 sqlite 自身默认） | `<undecided>` | 各部署盘型下状态库轻量探测时延实测 |

## 残余风险登记（未配置即不截断/不探测）

- 诊断截断类环境变量未配置时，崩溃现场 stderr/stdout/工具输入会按原样进入诊断记录，
  可能放大诊断/事件持久化体积；上线前需按上述测量结果回填截断上限。
- `GRAPE_OPENCODE_STATE_PROBE_MAX_BYTES` 未配置时，引擎崩溃诊断不执行状态库完整性探测
  （`state_db_probe` 仅含 `skipped=unconfigured`），损坏状态库仍可由其它错误分类兜底；
  需尽快补齐状态库大小/探测耗时测量后回填。