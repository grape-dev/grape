# AgentSphere 异常边界与轮询优化方案（CS3-02 / CS7-05）

对应评审项：CS3-02（边界过宽捕获）、CS7-05（固定间隔轮询放大网关 QPS）。

## 1. 目标与约束

- **CS3-02**：把“外部可预期故障”和“编程/契约错误”分开。外部故障继续按现有 `AgentSphereError` 分类、降级或返回 failed health；编程错误（`TypeError`、`AttributeError`、`NameError`、`KeyError`、`IndexError`、`ValueError`、`AssertionError`）直接上抛，保留原始堆栈，不再被静默归类为 `runtime_error`。
- **CS7-05**：远程沙箱没有事件/长连接通道，轮询是现状实现；目标是在不引入 WebSocket、不改协议、不改变成功路径的前提下，降低空闲轮询 QPS 和单次轮询命令数，并提供按网关的进程内预算与 429/quota 冷却。
- **不能改坏其他功能**：不改数据库、不改 API 契约、不改前端；devbox / cubesandbox 等其它云沙箱保持原有异常处理与健康检查行为。

## 2. CS3-02：异常分层方案比选

| 方案 | 做法 | 优势 | 劣势 | 取舍 |
| --- | --- | --- | --- | --- |
| A. 维持现状全量兜底 | 边界层继续 `except Exception` 全部转分类/降级 | 兼容性最好，调用方几乎不受影响 | 编程错误被吞，表现为错误的 `runtime_error` 或静默空凭据；排障只看业务错误，丢失真实堆栈 | 不选，正是评审指出的问题 |
| B. 统一收窄并直接修改共享基类默认行为 | 让 `CloudProviderBase.health/kill_sandbox` 对所有 provider 上抛编程错误 | 行为一致，未来 provider 自动受益 | 同一基类被 devbox / cubesandbox 共用，可能改变其健康检查/终止语义；影响面超出本 PR 评审范围，回归成本高 | 不选，风险过大 |
| C. 分层收窄 + provider hook（已落地） | `_PROGRAMMING_BOUNDARY_ERRORS` 在 `_agentsphere_common.py` 定义；`_classify_error` 对编程错误直接上抛；`CloudProviderBase._should_reraise(exc)` 默认 `False`，仅 `AgentSphereProvider` 覆盖；executor 凭据签发拆为“输入解析 `ValueError` 可回落”与“临时故障 `RuntimeError/OSError/TimeoutError` 可回落”，其余编程/导入错误上抛 | 改动局部；其他云沙箱行为不变；外部故障分类与降级保留；编程错误不再静默 | 需要维护编程错误清单；调用方若一直依赖“错误被吞”会在真实 bug 时首次看到异常，需要通过告警/日志接受这种显式失败 | **采用** |

### 落地边界

- `_agentsphere_common.py`：定义 `_PROGRAMMING_BOUNDARY_ERRORS`，提供 `_is_programming_error`、`_reraise_programming_error`；`_classify_error` 在分类前直抛编程错误。
- `agentsphere.py` / `_agentsphere_client.py`：边界层原有的三元组保护统一改为 `_reraise_programming_error` / `except _PROGRAMMING_BOUNDARY_ERRORS`，覆盖 `KeyError/IndexError/ValueError/AssertionError`。
- `cloud_base.py`：提供 `_should_reraise` 模板方法（默认 `False`）；`AgentSphereProvider` 覆盖为编程错误直抛，devbox/cubesandbox 默认行为不变。
- `executor.py`：`_issue_sandbox_git_proxy` 的 repo_key 解析只捕 `ValueError`；凭据签发只捕 `RuntimeError/OSError/TimeoutError`；`ImportError` 与其它编程错误不再被吞。

## 3. CS7-05：轮询优化方案比选

| 方案 | 做法 | 优势 | 劣势 | 取舍 |
| --- | --- | --- | --- | --- |
| A. 不改固定间隔 | 保持 ACP 0.5s、长命令默认 2s 固定 sleep | 实现简单，输出/完成延迟最低 | 多任务并存 QPS 线性放大；无网关兜底，429 会继续打 | 不选 |
| B. 简单拉长固定间隔 | 全局改 2s / 10s 固定轮询 | 实现最简单，空闲 QPS 稳定下降 | 所有任务（包括活跃流式输出）都变慢，短命令/完成检测延迟不可接受 | 不选 |
| C. 自适应退避 + 合并探测（已落地） | 空闲时 0.5→1→2s（ACP）、2→4→8s（长命令）并带 ±20% 抖动；收到数据/进度变化立即复位；ACP 把增量日志与退出标记合成一条命令，长命令完成探针合并 `done + exit code`；轮询基准固定为 2s 常量 | 空闲 QPS 约降 4 倍；活跃流仍按基准轮询，不牺牲常用场景；命令数减少；运行参数为固定模块常量，不提供配置入口 | 空闲时完成/输出感知存在上限延迟（ACP 最多约 2s，长命令最多约 8s）；合并 shell 命令需保证 quoting/失败语义一致，测试覆盖要求更高 | **采用** |
| D. 网关令牌桶 + quota 冷却（已落地，固定常量） | 按 `gateway_url` 维护进程内令牌桶（固定 20 QPS 常量）；遇到 `AgentSphereQuotaError` 记录 5s 冷却；轮询前申请令牌 | 多会话共享网关预算，避免瞬时突发打满；429 后自动退避；默认值不改变少量轮询场景 | **进程内预算不等于全局预算**：多主控/多 worker 进程各自有桶，总 QPS = 进程数 × 预算；阈值过紧会拖慢所有任务；调整为固定常量，需按网关实际配额调整需改代码发版 | **采用**，固定常量保护层而非硬限额 |
| E. 改 WebSocket/事件通道 | 网关推送沙箱事件 | 根本消除轮询，延迟最低 | 远程网关当前无事件通道；需要改 SDK/协议/网关和前端，超出本 PR 范围 | 不选（长期演进方向） |

### 落地参数

- 所有运行参数（分页、请求/刷新超时、长命令轮询基准、网关令牌桶）均为模块固定常量，`.env.example` 不再登记 AgentSphere 参数：
- 退避/抖动上限固定为模块常量：ACP `_ACP_POLL_BACKOFF_MAX_S=2.0`、`_ACP_POLL_JITTER_RATIO=0.2`；长命令 `_LONG_CMD_POLL_BACKOFF_MAX_S=8.0`、`_LONG_CMD_POLL_JITTER_RATIO=0.2`。
- 其余内部超时、重试、进度、PTY 等默认值全部保留为模块级固定常量，不暴露为环境变量。
- 合并探针只改变远程命令组织方式，不改变日志偏移量、退出码解析和清理流程。

## 4. 配置面收敛比选

| 方案 | 做法 | 优势 | 劣势 | 取舍 |
| --- | --- | --- | --- | --- |
| A. 全量 env（原 43 项） | 把所有常量都接 `GRAPE_AGENTSPHERE_*` 并登记 `.env.example` | 现场可调任意内部参数；参数来源逐项可查 | 配置面膨胀，多数是内部超时/重试/抖动，运维不应逐个配；易误配；文档与测试维护成本高 | 不选 |
| B. 全部固定常量（采用） | 分页/超时/刷新/轮询基准/网关令牌桶与内部退避/抖动/重试/PTY 全部模块固定常量，`.env.example` 不登记任何 AgentSphere 参数 | 配置面最小；默认行为不变；内部算法稳定可测；文档与代码一致 | 现场调整任意参数都需改代码发版 | **采用** |
| C. 完全不暴露 env（全部固定常量） | 所有参数编译期固定，不保留任何环境变量 | 最简单、最不容易配错 | 网关 QPS、请求/刷新超时、分页、轮询基准无法按现场调整，遇网关限流只能发版 | 不选 |

## 5. 影响面与回归策略

- **受影响**：AgentSphere ACP 传输层、AgentSphere 长命令轮询、AgentSphere provider/adapter 异常边界、executor 凭据签发兜底、设计文档。
- **不受影响**：devbox / cubesandbox 的异常与健康检查（opt-in 默认关闭）；数据库结构；HTTP API；前端资源；其他沙箱后端；任务成功路径。
- **测试**：`tests/runtime/test_agentsphere.py` 新增编程错误直抛、provider opt-in、自适应间隔、ACP 合并退出标记、executor 编程错误上抛/临时故障回落用例；同时执行 AgentSphere 全量、`test_agentsphere` 相关、`check-secrets`、`check-arch`、`sandbox_manifest_drift`、`check-i18n-usage`、`qa-user-mgmt`。
- **上线建议**：默认配置即保守可用；网关实际配额较紧时需要调整须改代码常量（当前不提供 env 覆盖），需全局限额时后续接入共享存储计数。