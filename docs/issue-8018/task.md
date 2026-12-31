# Issue #8018 Task Breakdown

- [x] 接入卡/白名单：`MANIFEST.config_schema`、`template_schema`、`ui_schema`、`validate_extra_config`、`normalize_db_config`、`parse_config_file` 同源字段。
- [x] 注册表：模块导出 `PROVIDER`/`ADAPTER`，经 `backends/__init__.py` 自动发现；更新 MANIFEST drift 冻结 priority。
- [x] 契约实现：`AgentSphereSandbox`/`AgentSphereProvider`/`AgentSphereAdapter` 覆盖首批能力；错误分类可诊断。
- [x] 模板映射：provider 级 `gateway_url` 兜底，模板级 `template_id`/`engines`/`gateway_url`/`sandbox_url` 按模板隔离。
- [x] 依赖：pyproject 可选 extra 与 requirements 注释。
- [x] 测试：mock/fake 正向与错误路径、required/preferred 不回落 cubesandbox、既有 sandbox 回归与 manifest drift 通过。

## 审查整改（第 1 轮）

- [x] 元数据 dict 列表形态直接按 `sandbox_id` 解析，不再自递归（CS3-08-1）。
- [x] 按 id 的 connect/kill/list/metadata 依配置模板遍历各自 gateway；跨 gateway 404 不再当作已销毁（CS3-06-1）。
- [x] `read_file_bytes` 优先 `files.read(path, format="bytes")`，再回退 `files.read_bytes`，不做文本解码往返（CS3-08-2）。
- [x] 外部 SDK 调用：provider `connect_sandbox`/`_do_kill_sandbox` 复用 `CloudProviderBase._audit_external_call`；与 `cubesandbox.py` 同口径（审计 sink 缺失时为 no-op）。
- [x] 补 4 类边界用例：dict 列表元数据、跨 gateway 的 connect/kill/list、非 UTF-8 字节往返、模板解析回退。

## 审查整改（第 2 轮）

- [x] `target_template_ids` 纳入配置顶层 `template_id` 并置首，与 `resolve_template_target` 同口径；补默认模板不在 `templates` 列表时的 connect/list/kill 用例（CS3-08-3）。
- [x] 默认值 10/3600/30/300 收敛为模块级常量（CS2-01-1）。
- [x] connect/kill 审计 allow 结果补用例看护（C4-S2）。
- 模板级 `engines`：当前仅随模板解析存储，探测结果以箱内实测为准；配置字段暂按预留处理（CS1-18-1，见 spec Scope）。

## 审查整改（第 3 轮）

- [x] `secure` 改为 provider 配置项，AgentSphere 默认 `false`（网关仅 HTTP）；DB/配置文件/客户端三处统一，保存时拒绝 `true`，依据和风险写入 spec。
- [x] AgentSphere 依赖保持可选 extra；不进入 Worker 默认依赖。
- [x] `sandbox_url` 使用 provider/模板 Gateway 映射，不再向 E2B 传未识别 `gateway_url`。
- [x] AgentSphere Hermes ACP transport 与行为测试。

## 全局管理面整改

- [x] 全局 Provider/Worker 管理面从 `/api/settings/sandbox-platforms` 读取平台，不再硬编码 CubeSandbox/DevBox。
- [x] `ProviderForm` 按平台 `ui_schema` 渲染并提交动态字段；平台下拉、筛选与 Worker 表单共用同一平台列表。
- [x] 平台列表接口允许管理台 JWT（`require_no_session_token_or_admin`）读取，普通用户/API Key 语义不变。

## 数值来源与可配置项（第 12 轮收敛）

- `_LIST_PAGE_LIMIT=100`、`_LIST_MAX_PAGES=50`：容量预算来自平台运维约定（单次列表覆盖常见环境且总上界 100×50=5000 台，超出即输出 `truncated` warning 防静默截断），为固定常量，不提供环境变量覆盖。
- `_LONG_CMD_TAIL_BYTES=65536`：与既有 64 KiB 单次日志返回上限及 `tail -c 65536` 尾读实现对齐，控制单条长命令返回体量；固定模块常量。
- `_LONG_CMD_POLL_DEFAULT_S=2.0`（下限 1s、上限 30s）：业务要求为 3s 级命令完成延迟不超过 2s；上下限避免高频探针与超长等待；为固定常量，不提供环境变量覆盖。空闲轮询按 2→4→8s（上限 8s、受 30s 固定上限约束）自适应退避并带 20% 抖动；ACP 空闲轮询按 0.5→1→2s 退避（退避上限/抖动为模块固定常量，不提供 env）。按 gateway_url 的进程内令牌桶默认 20 QPS（固定常量，不提供 env 关闭开关），quota/429 触发短冷却；详见 `docs/issue-8018/optimization-plan.md`。
- `_LONG_CMD_TAIL_TIMEOUT_S=15`、`_GIT_CRED_MKDIR_TIMEOUT_S=10`、`_GIT_CRED_CONFIG_TIMEOUT_S=20`、`_DEFAULT_RUN_CMD_TIMEOUT_S=60`、`_UPLOAD_SKILL_RETRY=2`、`_UPLOAD_SKILL_MAX_TIME_S=60`、`_UPLOAD_SKILL_TIMEOUT_S=120`、`_PTY_DEFAULT_ROWS=50`、`_PTY_DEFAULT_COLS=200`：平台运营默认值（本需求设定），集中为模块级固定常量，不通过环境变量暴露；生产首轮观测后回填实测建议值（不阻塞上线）。
- `_DEFAULT_REQUEST_TIMEOUT=30`、`_DEFAULT_REFRESH_TIMEOUT=300`：平台运营保守默认值（本需求设定；30s 为 SDK 单请求兜底，300s 与 E2B 默认生命周期同族），为固定常量，不提供环境变量覆盖。
- 拆分模块常量统一归口：`_REPO_PROBE_TIMEOUT_S=10`、`_REPO_INIT_TIMEOUT_S=15`、`_REPO_CONFIG_TIMEOUT_S=10`、`_REPO_SETUP_TIMEOUT_S=5`、`_GIT_CRED_CURL_MAX_TIME_S=10`、`_HOME_PROBE_TIMEOUT_S=10`、`_LONG_CMD_PROGRESS_TAIL_BYTES=400`、`_LONG_CMD_PROGRESS_LOG_CHARS=160`、`_LONG_CMD_KILL_GRACE_S=1`、`_LONG_CMD_CLEANUP_TIMEOUT_S=10`：本需求按“短探针 5–15s 同族、长命令进度与 TERM→KILL 收敛保守值”设定的运营默认值（待真实 AgentSphere 网关/命令耗时观测后回填），固定模块常量，不提供 env。
- `_ACP_MAX_LINE_BYTES=10MiB`、`_ACP_SETUP_TIMEOUT_S=5`、`_ACP_CMD_TIMEOUT_S=600`、`_ACP_POLL_INTERVAL_S=0.5`、`_ACP_START_GRACE_S=0.5`、`_ACP_READLINE_TIMEOUT_S=30`、`_ACP_STDERR_TAIL_CHARS=2000`：ACP 输出行上限与启动/读取/日志尾读的运营保守默认值（本需求设定，待 ACP 输出体积与延迟实测回填），固定模块常量，不提供 env；轮询间隔为固定模块常量，不读取任何环境变量。

## 审查整改（第 6-7 轮）

- [x] `git_proxy_base` 保留在 provider 配置 schema/白名单供旧配置读取，**不出现在管理面表单**；`normalize_db_config`/`validate_extra_config` 保留该字段（第 6 轮 CS1-18）。
- [x] executor 在仓库 materialization 前签发仓库绑定 `gcred_` 一次性券并经 `GitProxyRepoConfigurer.configure_git_proxy(proxy_base, credential)` 传入；代理模式下沙箱 `GIT_BOT_TOKEN` 为 `gcred_` 且剥离上游 VCS token，补 executor 调用链用例（第 6 轮 CS1-17）。
- [x] mgmt 入口 `/api/llm-proxy/t1/{task_id}/{path:path}` 路由与无票 401 断言（第 6 轮 C4-01）。
- [x] MANIFEST 声明 `pty`，同步旧 no-pty 断言；drift 守卫与 L0 manifest 全绿（第 7 轮 CS8-05-1）。
- [x] PTY 用例注入假 `PtySize`，不依赖可选依赖 `e2b`（第 7 轮 C4-01）；抽取统一 `_resolve_pty_size_cls()`（CS1-14-1）。
- [x] `run_long_cmd` 以 `setsid` 独立会话启动并记录 PID/PGID，超时对进程组 TERM→KILL 并清理标记/日志/pid（第 7 轮 CS3-08-1）。
- [x] 轮询间隔固定 2s（钳制 1–30s），超时文案使用 `time.monotonic()` 实际耗时（第 7 轮 B2-01/CS2-01-1）。
- [x] `ExecHandle.wait` 与 PTY `wait` 的异常解包用例、5xx status/文本分类用例（第 7 轮 C4-02）。
- [x] spec/plan 删除“不声明 PTY/streaming”旧表述并同步本轮实现与验收。

## 数值来源与可配置项（第 7 轮收敛）

- `_LIST_PAGE_LIMIT=100`、`_LIST_MAX_PAGES=50`：固定模块常量，不提供 env 覆盖（容量预算 5000 台上限，超限 warning）。
- `_LONG_CMD_TAIL_BYTES=65536`：与既有 64 KiB 单次日志返回上限及尾读实现对齐（当前为固定模块常量，第 24 轮配置面收敛后不再提供 env 覆盖）。
- `_LONG_CMD_POLL_DEFAULT_S=2.0`（下限 1s、上限 30s）：业务要求 3s 级命令完成延迟不超过 2s；上下限防高频探针/超长等待（固定模块常量）。
- `_LONG_CMD_PROGRESS_POLLS=3`：每 3 次轮询输出一次进度，与 cubesandbox 每 4 次同量级。
- `_LONG_CMD_PROBE_TIMEOUT_S=15`、`_LONG_CMD_MARKER_TIMEOUT_S=10`、`_LONG_CMD_TAIL_TIMEOUT_S=15`：与既有 sandbox 标记/探针命令超时同族（10–15s）。

## 审查整改（第 8-9 轮）

- [x] 凭据持久化仅在 proxy 模式且 `credential` 为 `gcred_` 时执行；direct 回退不落盘上游长期 VCS token（第 9 轮 CS3-08-4），测试覆盖 direct 不落盘、proxy 落 `gcred_`。
- [x] askpass 在密码查询时携带会话 token 调 `/api/repos/{provider}:{owner}/{repo}/git-credential?one_shot=true` 刷新 `gcred_`（默认 600s TTL，任务终态吊销），失败回退初始券（第 9 轮 CS3-08-5）。
- [x] ACP 主链路 `_build_acp_envs` 感知 gcred_：代理模式下剥离上游长期 VCS token 并设置 `GIT_BOT_TOKEN=gcred_`（第 8-9 轮 CS1-17-2），补 ACP 分支行为断言（C4-03）。
- [x] executor 代理 base 优先解析 provider 配置 `git_proxy_base`，缺省回落环境变量 `GRAPE_GIT_PROXY_BASE`（第 8-9 轮 CS1-18-2），补 config-only executor 行为用例（C4-04）。
- [x] 5xx 文本分类限定 HTTP/status 语境与标准 5xx 短语，避免将 `read 512 bytes...` 等误判为 `transport_error`（CS2-04-2）。
- [x] 同步 spec/task 说明凭据持久化范围、proxy/direct 差异、TTL 与任务终态吊销边界（CS8-05-3）。

## 数值来源与可配置项（第 8-9 轮收敛）

- `_GIT_CRED_MKDIR_TIMEOUT_S=10`、`_GIT_CRED_CONFIG_TIMEOUT_S=20`：与短探针/配置命令超时同族（10s 短操作、20s git config 写入）；当前为固定模块常量，第 24 轮配置面收敛后不再读取环境变量。

- `_LONG_CMD_TAIL_TIMEOUT_S` 由 30s 收敛为 15s，与探针/标记同属 10–15s 同族，不再单列 30s 出处（B2-02）。

## 审查整改（第 10 轮）

- [x] 代理凭据只对显式支持 Git 代理克隆的后端生效：能力由 `GitProxyRepoConfigurer` Protocol 表达，仅 AgentSphere 实现 `configure_git_proxy`；executor 对 devbox/cubesandbox 不再签发 gcred、不再替换/剥离它们进程 env 的长期 VCS token（修复跨后端污染）。
- [x] `quota_exceeded` / `transport_error` 落为独立异常类（`AgentSphereQuotaError.code="quota_exceeded"`、`AgentSphereTransportError.code="transport_error"`），不再只写在消息前缀。
- [x] SDK 补丁 install 幂等：`_load_e2b_sdk()` 首次应用后在 sdk 对象打标记，重复构造 provider/list/health 不再反复执行补丁 install。
- [x] 沙箱内凭据刷新失败留痕：askpass 刷新失败时向 `/home/user/.grape/git-credential-refresh.log` 追加一行原因再回落初始券（仍不落任何长期 token）。
- [x] `secure` 表单项标签改为「安全连接（HTTPS；HTTP 网关请关闭）」；默认值统一为 `false`（网关仅 HTTP），保存时拒绝 `true`。
- [x] `ExecHandle.wait(timeout=...)` / PTY `wait(timeout=...)` 透传 timeout（SDK 不支持时由 `_call_fn` 过滤）。
- [x] 补回归用例：非代理后端不签发 gcred、错误码细分、补丁 install 幂等、刷新失败日志、secure 标签；`test_agentsphere.py` 66 passed。

## 审查整改（第 11 轮）

- [x] A10/A11 架构阻断：runtime → mgmt 的内部 import 收口到跨域公共契约 `src.domains.mgmt.public.issue_git_credential`；`executor.py` 不再直接 import `mgmt.git_credential_grant`，并新增 AST 依赖方向守卫测试。
- [x] D1 国际化：`FormField/FormGroup` 增加 `label_key/title_key` 并随 `to_dict()` 下发；AgentSphere `ui_schema` 全部改由 i18n key 驱动，ProviderForm 动态字段拆到 `ProviderDynamicFields.vue` 并按 `tr(label_key)` 渲染；zh/en `admin.global_workers` 补齐 7 个 key。
- [x] B2 数值来源：`_DEFAULT_TIMEOUT=3600` 对齐 devbox/cubesandbox 默认值、`_DEFAULT_MAX_SANDBOXES=10` 对齐 `ParsedConfig.max_sandboxes` 与 cubesandbox 默认值并写明来源；其余未拍板运行参数（分页/长命令/凭据/请求超时）统一集中为模块固定常量并写明来源。（第 24 轮配置面收敛：所有参数均为固定模块常量，`.env.example` 不登记 AgentSphere 运行参数。）
- [x] C2/C3 外部调用可观测：Provider 增加 `_call_audited()`，health/list_templates/list_sandboxes/sandbox_metadata/kill_sandbox 统一写入外部调用审计并记录耗时/结果日志；沙箱 create 成功/失败/缺 ID 三条路径均通过 provider 审计回调落 `sandbox_access` 事件。
- [x] CS3-01 静默异常：分页 `next_items()` 失败改为带条数与异常类型的 warning 后显式截断返回；补丁标记、PTY/传输 close、清理等原 `except: pass` 全部补日志上下文；`_accepts_kwarg` 探针收窄为 `(TypeError, ValueError)`。
- [x] CS3-02 宽泛异常：Adapter health/list/metadata/kill 对 `TypeError/AttributeError/NameError` 编程错误直接上抛，仅对 SDK/网络类错误转换/兜底。
- [x] CS1-17 死代码：删除未使用的 `_sdk_locked` 与 `AgentSphereClient.create_sandbox(task_id=...)` 参数；CS2-07 修复 `scripts/sandbox_manifest_drift.py` 缩进；CS8-03 前两个测试改为 Node 实际执行 `createAdminApi`/`filterProviderFields` 行为断言 + schema 契约与最小源码守卫。
- [x] 验证：新增 `tests/arch/test_domain_boundaries.py` 依赖方向守卫；相关 pytest 全绿；前端重构建后 `all-views.css` 版本抬到 496、重算 source/cache 棘轮；`check-arch`、`check-secrets`、`qa-user-mgmt` 全量复检通过。

## 审查整改（第 12 轮）

- [x] D1 补齐 DevBox / CubeSandbox：AgentSphere 保留显式 `label_key/title_key/help_key/placeholder_key`；DevBox/CubeSandbox 保持零改动，由 `adminPlatformFields.js` 按 `platform_field_<name>` / `platform_group_*` 统一解析；`ProviderDynamicFields.vue` 使用同一解析链；zh/en `admin.json` 补齐三后端字段与分组词条；新增三后端 schema 可翻译性校验用例。
- [x] A13 可观测：新增 `src/kernel/agentsphere_metrics.py` 注册 `grape_agentsphere_operations_total` 与 `grape_agentsphere_operation_duration_seconds`（operation/outcome/reason 聚合，low-cardinality，经 `src.domains.insight.observability.agentsphere` 接入）；Provider 与沙箱接口统一经 `_op_scope` 写 Tempo `feature_span` + `external_call_span`、Pyroscope `feature_profile`，并输出含 `outcome/reason/duration_ms/error_type` 的接口日志（凭据/命令已脱敏）。
- [x] B2 数值来源：分页/长命令/凭据/请求/技能上传/PTY 等剩余默认值集中为模块常量并在 task/spec 登记来源；不提供环境变量覆盖，不再保留 `<undecided>` 占位。（第 24 轮配置面收敛：所有参数均为固定模块常量，不提供环境变量覆盖。）
- [x] C2 运行期日志：`run_cmd`/`run_long_cmd`/`_do_run_command`/文件读写/`file_exists`/`list_files`/`pty_create` 及 Provider 审计接口均带接口级日志。
- [x] C3 生命周期审计：`_do_kill` 成功、`not_found`、失败（以及 SDK 句柄与 client 两条路径）全部写审计事件并区分 outcome。
- [x] CS3-01 异常语义：`file_exists` 仅对 not_found 返回 False，探测失败按 TransportError 上抛并带 warning；`_exited` 不再吞上传输错误；CS4-21 创建响应缺 ID 时主动 kill/close 清理孤儿并记录 `orphan_cleaned`。
- [x] CS1-14 去重：`ProviderForm`/`useGlobalWorkersActions` 共用 `providerGroupsFor`；动态字段样式上移到父表单 `:deep`，子组件不再复制；CS2-07 修正 `__all__` 缩进。
- [x] 验证：新增 metrics/trace/profile、运行期日志、kill 审计、孤儿清理、file_exists 错误语义、三后端 schema i18n 用例。`pytest` 见下方最新结果；合规/架构/QA/前端棘轮全量复检。

## 审查整改（第 13 轮：按云沙箱架构拆分重构）

- [x] 将 AgentSphere 大文件按后端协作组件拆分，入口仍为 `backends/agentsphere.py`（`agentsphere.py` 由约 2920 行降到约 1490 行，`AgentSphereSandbox` 由约 901 行降到约 590 行，不再是巨型单类；私有模块以下划线开头，不参与后端自动发现与 manifest drift 对账）：
  - `_agentsphere_common.py`：配置归一化、模板解析、错误分类、脱敏、可观测上下文等公共原语；
  - `_agentsphere_client.py`：E2B/AgentSphere SDK 客户端与分页/列表/元数据/健康探测；
  - `_agentsphere_repo.py`：仓库物化、skill 解包、sandbox 内 Git askpass 与一次性 gcred 刷新；
  - `_agentsphere_long_cmd.py`：长命令 setsid 启动、轮询、进程组清理；
  - `_agentsphere_transport.py`：ACP transport。
- [x] ACP transport 改为增量读取协议：不再每 0.5s `read_file_bytes(out.jsonl)` 整文件重读（O(n²) 流量），改为携带 `read_offset` 的容器侧 `tail -c +offset | base64` 增量拉取，只传输新增字节；新增断点偏移回归用例断言不重读前缀且不调用整文件读取。
- [x] 验证：`pytest` 9 套件 167 passed（新增 transport 增量读取用例）；`ruff --select F,E9` 新拆分模块零告警；`check-arch`、`check-secrets`、`sandbox_manifest_drift`、`qa-user-mgmt` 重新通过。

## 审查整改（第 14 轮：发现项核对与优化）

- [x] 问题 1（中）：`_agentsphere_repo.py` 缺 `bot_token` 且 `repo_url` 存在时改为 `log.warning`，写明 repo host 与 `repo_dir` 为空，避免静默失败。
- [x] 问题 2（低）：`warn_http_gateway_secure()` 在 `validate_extra_config` 与客户端创建前提示 HTTP 网关配 `secure=true` 的错误组合；`secure=false` 不告警，同一客户端只提示一次。
- [x] 问题 3（低）：`MANIFEST.sdk` 增加完整 `packages` 三件套列表；`test_L0_manifest.py` 校验可选 `packages` 为字符串列表且包含 `package`，补 AgentSphere 断言。
- [x] 问题 4（低/文档）：spec 区分“对外接口/能力”与 `MANIFEST.capabilities` 沙箱能力词表，说明 `connect/list_sandboxes/metadata` 不进入 `ALLOWED_CAPABILITIES`。
- [x] 问题 5（信息）：2s 轮询默认值对应 3s 级完成延迟目标，固定 2s（钳制 1–30s）；已在数值来源与 spec 中说明 RPC 密度，慢链路可调大。
- [x] 问题 6（平台耦合）：`engine/agent.py` 的本地 worker 服务基址改写不再硬编码三个环境变量，改为复用 `kernel/service_diagnostics.py` 的 `SERVICE_BASE_ENV_KEYS` + `SERVICE_BASE_FOLLOW` 策略表；缺失服务基址检查同样复用词表，行为不变。
- [x] 验证：`pytest` 相关 11 个测试文件 161 passed（1 项 `test_issue_1858_service_base_url.py::...::test_same_host_different_port_vcs_issue_preserved` 为 `origin/dev` 已存在失败，已用干净 `origin/dev` 复现并排除）；`check-secrets` 6612 文件、`check-i18n-usage`、`check-css-vars`、`check-arch`、`check_duplicate_defs`、OpenAPI 完整性、`sandbox_manifest_drift` 全通过。

## 审查整改（第 15 轮：PR !5020 评论 214620123 / 214620177）

- **B2 魔法数字未文档化**：拆分模块所有硬编码超时/阈值收口到 `_agentsphere_common.py` 命名常量（repo 探针/初始化/配置/安装、git 凭据 curl、HOME 探针、长命令进度尾读/日志截断/TERM 宽限/清理、ACP 行上限/初始化/命令超时/轮询/启动宽限/readline/错误尾读），每个常量附“运营保守默认值，待实测回填”数值来源注释；`task.md` 数值来源章节与 `.env.example` 同步登记来源；轮询默认值与运行时读取统一走 `_LONG_CMD_POLL_INTERVAL_ENV` 单一入口。（第 24 轮配置面收敛：所有运行参数均为固定模块常量，不提供环境变量覆盖，`.env.example` 不登记 AgentSphere 参数。）
- **CS1-17 死代码/双入口**：`agentsphere.py` 重复转发导入块收为保留公开异常与当前实际使用符号；拆分模块未使用的异常/常量别名全部删除，测试改为直接从 `_agentsphere_common` 导入；`_agentsphere_repo.py` askpass 里被写坏的 Bearer 行恢复为环境变量引用并加断言。
- **CS1-01/CS1-02 大类与超长函数**：`AgentSphereSandbox` 由 ~590 行/75 方法拆为 7 个内聚 mixin（Repo 门面、生命周期、状态、能力、命令、长命令、文件），主类仅保留初始化/审计/客户端与 5 个契约 shim（`run_cmd`/`pty_create`/`write_file`/`read_file`/`supports_pty`，保证 manifest 契约按类直接成员检查通过），主类 <120 行、直接方法 9 个；`_prepare_long_cmd` 拆出长命令准备段、`_run_long_cmd_impl` 降为编排；ACP 增量传输保留。
- **CS3-02 宽泛异常**：repo/long_cmd/transport 的异常捕获收窄为 `(AgentSphereError, OSError, RuntimeError, TimeoutError, ValueError)` 具体元组；`agentsphere.py`/`_agentsphere_client.py` 的 SDK 边界分类保留统一 `_classify_error`，并全部加前置 `TypeError/AttributeError/NameError` 编程错误直接上抛（不再被吞成 transport/quota）；`_op_scope` 为唯一集中遥测边界（记录后原样重抛）；common 中可选观测初始化/PTY 探测/补丁标记收窄为 ImportError/AttributeError/TypeError/Runtime/ValueError。

## 审查整改（第 16 轮：PR !5020 第 6 轮双轨审查 214649727）

- **CS1-02 RepoManager 再拆分**：`_agentsphere_repo.py` 的 `AgentSphereRepoManager` 从 416 行/18 方法降为 196 行/8 方法，只保留仓库物化编排（configure_after_base/_resolve_clone_target/_ensure_repo/init/remote/excludes/fetch）；新增 `_agentsphere_repo_parts.py` 四个内聚协作者：`AgentSphereGitCredentials`（凭据目录/askpass/凭据刷新 gcred、代理解析）、`AgentSphereSkillUploader`（skill 包下载解压）、`AgentSphereEnvironmentChecker`（工具链预检）、`AgentSphereWorkspaceState`（repo_dir/skill_dir/仓库探针）。
- **CS1-01 长函数**：`_do_kill` 68→6 行（拆 `_kill_with_handle`/`_kill_with_client`/`_audit_kill`/`_handle_kill_error`，统一审计/错误分支）；`_normalize_template` 56→16 行（拆 `_normalize_template_engines`）；`connect_sandbox` 57→28 行（拆 `_new_connect_sandbox`/`_connect_template`）。
- **CS3-06 忽略返回值**：`_agentsphere_repo_parts.py` 凭据目录 `mkdir/chmod` 失败与 credential/askpass 配置失败改为 `log.error` + 上抛 `AgentSphereRuntimeError`（经 `_ensure_repo` 归为仓库物化失败）；`_write_repo_excludes` 非零退出同样错误上抛；`_init_repo_dir` 的 `git config user.*` 非零退出显式 `log.warning`。
- **CS1-17 死分支**：删除 5 处 `except Exception` 块内与前置 `except (TypeError, AttributeError, NameError)` 重复的不可达 `isinstance` 保护。
- **CS8-05 文档与参数一致**：`_LONG_CMD_POLL_MIN_S=1.0` / `_LONG_CMD_POLL_MAX_S=30.0` 改为固定常量，不再读取未登记的 MIN/MAX 环境变量；轮询间隔为固定常量（1–30s 钳制），不再读取任何环境变量，`.env.example`/spec/task 口径一致。
- 需人工复核项（未改代码）：E2B 升级时 traffic token 注入回归（create→run_cmd→file→pty 真实联调）；SDK 边界 `KeyError/IndexError/ValueError` 是否继续直抛（当前统一 `_classify_error`，编程错误已有直抛保护）；固定间隔/0.5s 远程轮询按网关 QPS 配额确认是否加退避（留待人工复核）。

## 审查整改（第 17 轮：架构守护 214650158 D1）

- **D1（BLOCKED）RuntimesView/SandboxView 未消费 ui_schema i18n key**：`composables/adminPlatformFields.js` 新增共享翻译辅助 `schemaText` 与 `schemaGroupTitle/schemaFieldLabel/schemaFieldHelp/schemaFieldPlaceholder/schemaOptionLabel`（统一从 `admin.global_workers.<key>` 取词，缺 key/缺语言包回退原始 title/label）；`RuntimesView.vue` 沙箱凭据平台动态字段与 `SandboxView.vue` Provider 详情/表单动态字段改为优先消费 `title_key/label_key/help_key/placeholder_key`（含 select 选项 `label_key`），仅无 key 时回退 label/title；`_agentsphere_common.py` 的 `secure` 字段兜底 label 由中文改为英文（中文仍由 `platform_field_secure` 词条提供），消除中英文界面混显。
- 前端真实重建 `npm run build` 并运行 `scripts/recompute_frontend_bundle_ratchet.py` 重算 FROZEN/SHIPPED（runtimes-view.js/sandbox-view.js/admin-view.js 源指纹变更，27 chunk 重写）。

## 审查整改（第 18 轮：架构守护 D1 必填提示 i18n）

- **D1 必填校验提示未消费 i18n key**：`RuntimesView.vue` 与 `SandboxView.vue` 的必填拦截提示参数从原始 `f.label || f.name` 改为共享辅助 `resolveFieldLabel(f)`（key 优先、缺失回退原 label）；`all-views.css?v=499`、指纹 `ae88f83cf1259670` 已按真实构建重算。

## 审查整改（第 19 轮：双轨审查 CS3-08 动态表单字段残留）

- **CS3-08 边界零防御（动态表单字段未重置）**：`useGlobalWorkersActions.js` 的 `fillPlatformFields` 对当前平台 schema 中未出现在 `values` 的字段显式写回默认值（不再仅在 `!(name in form)` 时赋值）；新增 `clearPlatformFields` 在 `resetProviderForm`、`openEditProvider`、`onPlatformChange` 先清除旧平台动态字段再填充；新增 JS 回归 `tests/api/js/test_admin_global_workers_auth_7887.mjs` 第 5 组用例覆盖连续编辑/切换平台/重置表单不残留上一 Provider 的 `gateway_url`/`timeout`。

## 审查整改（第 20 轮：D1 SandboxView Options API 绑定修复）

- **D1（BLOCKED）SandboxView 模板/必填校验引用未挂载实例方法**：`SandboxView.vue` 为 Vue 3 Options API，顶层 ES import 不会暴露给模板或 `this`；共享辅助函数改为以 `schema*` 原名导入，并在 `methods` 中挂载 `resolveFieldLabel/resolveGroupTitle/resolveFieldPlaceholder/resolveOptionLabel/resolveFieldHelp`，模板与 `saveProvider()` 必填提示统一走同一实例入口；RuntimesView 为 `script setup` 保持直接导入绑定。

## 审查整改（第 21 轮：双轨审查 CS1-14 双层审计重复）

- **CS1-14 Adapter 外层与 Provider 内层重复审计**：`AgentSphereAdapter.health_check` 去掉外层 `provider._call_audited("health", ...)`，直接调用 `provider.health()`，由 `AgentSphereProvider._do_health_check` 内的唯一审计边界按真实成功/失败写一次结果；`AgentSphereAdapter.kill_sandbox` 去掉外层 `_call_audited("kill_sandbox", ...)`，直接调用 `provider.kill_sandbox`，由 `_do_kill_sandbox` 的单一审计/遥测边界记录 allow/deny（避免 SDK 失败被内层转为 False 后外层仍误记 allow）。

## 审查整改（第 22 轮：同步最新 dev 并集）

- 同步 `origin/dev` @ `7d717a1bf3`（含前端 bundle 重建）；冲突文件取 dev 侧后按本 PR 源码真实重建 `npm run build` 并重算 FROZEN/SHIPPED；`all-views.css` 版本由 PR 侧 500 与 dev 侧 496 并集抬至 `501`，指纹 `a6d4134d8eb9151f`。

## 审查整改（第 23 轮：CS3-02 异常边界 + CS7-05 轮询优化）

- 异常分层：新增 `_PROGRAMMING_BOUNDARY_ERRORS`（定义在 `_agentsphere_common.py`，通用层不持有该常量）/ `_reraise_programming_error`，`_classify_error` 对 `TypeError/AttributeError/NameError/KeyError/IndexError/ValueError/AssertionError` 直接上抛；AgentSphere adapter/client 边界统一收口；`CloudProviderBase` 提供 `_should_reraise(exc)` 模板方法（默认 `False`），仅 `AgentSphereProvider` 覆盖为编程错误直抛，devbox/cubesandbox 行为不变；`executor._issue_sandbox_git_proxy` 凭据签发只捕 `RuntimeError/OSError/TimeoutError`，repo_key 输入错误单独捕 `ValueError`。
- 轮询优化：ACP 空闲轮询 0.5→1→2s 自适应退避+±20% 抖动，合并增量日志与退出标记为单条远程命令；长命令完成探针合并 `done + exit code`，空闲轮询 2→4→8s 退避（受 30s 上限约束）；按 `gateway_url` 的进程内令牌桶固定 20 QPS（固定常量），quota/429 短冷却。方案比选与影响面见 `docs/issue-8018/optimization-plan.md`。

## 审查整改（第 24 轮：配置面收敛）

- `.env.example` 不登记 AgentSphere 运行参数：分页/超时/刷新/轮询基准/网关令牌桶全部为模块固定常量。
- 退避/抖动上限、内部探针/仓库/ACP/长命令超时、重试、进度、PTY 默认值全部改为模块固定常量，不再通过环境变量覆盖；默认值与行为不变；方案比选与影响面见 `docs/issue-8018/optimization-plan.md`。

## 审查整改（第 25 轮：CS4-24 / CS1-18 / CS1-14）

- CS4-24：`_log_long_cmd_progress` 改为显式接收 `log_file` 参数并直接构造 `tail -c <bytes> <log_file>`，不再从 `tail_cmd` 字符串反解析日志路径；新增回归用例断言进度命令含真实日志文件路径。
- CS1-18：`_next_poll_interval` 删除未使用的 `attempt` 参数；ACP transport 删除 `_idle_polls` 计数；长命令仅保留用于进度输出的 `polls`，不再向退避函数传无效计数。
- CS1-14：编程错误类型清单元组在 `_agentsphere_common._PROGRAMMING_BOUNDARY_ERRORS` 定义一份，`agentsphere` 使用同一常量，删除重复定义。
- CS8-05：清理 `task.md` 历史段落中已删除的两个 git 凭据超时环境变量说明，统一标注所有运行参数为固定模块常量、`.env.example` 不登记 AgentSphere 参数；同步更新 `optimization-plan.md` 与第 23 轮记录，将已删除的旧编程错误常量名统一更正为定义在 `_agentsphere_common.py` 的 `_PROGRAMMING_BOUNDARY_ERRORS`。

## 审查整改（第 26 轮：同步最新 dev e49f1740）

- 同步 `origin/dev` @ `e49f17401b`（含模板/场景市场/暗色模式/i18n 语言包缓存与指纹修复）。
- 前端产物冲突文件（`shell/index.html`、bundle source/cache version ratchet）先取 dev 侧，再按本 PR 合并后源码真实执行 `npm run build` 并重算 FROZEN/SHIPPED；`admin-view.js`、`runtimes-view.js`、`sandbox-view.js` 源指纹已更新，全部页面 chunk 键与注入 CSS 键按真实产物重写。
- dev 与 PR 双侧样式/语言包并集再抬一档：`all-views.css?v=523→524`（指纹 `10d51fe975d6b025`）；语言包指纹 `e64442599b9f3f04`，四页 i18n cacheVer 抬至 index `304` / admin `20261228-6` / register,forgot `257`。

## 上线前仍需人工/环境动作（非代码可闭环）

- 真实 AgentSphere/E2B 环境端到端验证（建 provider→模板探测→建沙箱→代理 clone→ACP 流式→PTY→长命令→kill），回填真实 SDK 行为。
- worker 依赖只保留 `e2b==2.42.0` 与 `e2b-code-interpreter==2.9.1`；traffic token 注入由仓库内 `_agentsphere_e2b_token` 模块在 `_load_e2b_sdk()` 时自动安装，无需外部 wheel 或额外安装步骤。

## 运行常量与来源

以下数值均为模块固定常量，不是业务 SLA；默认值与 Provider 表单默认值一致，不提供环境变量覆盖。

| 常量 | 默认 | 说明 |
|---|---|---|
| `_DEFAULT_MAX_SANDBOXES` | 10 | Provider「容量」字段默认值（表单范围 1–20）；按 provider 配置覆盖 |
| `_DEFAULT_TIMEOUT` | 3600 | Provider「超时（秒）」字段默认值，沙箱生命周期上限 |
| `_DEFAULT_REQUEST_TIMEOUT` | 30 | SDK 单请求保守上限（固定常量） |
| `_DEFAULT_REFRESH_TIMEOUT` | 300 | 生命周期 refresh 默认额度（固定常量） |
| `_LIST_PAGE_LIMIT` / `_LIST_MAX_PAGES` | 100 / 50 | 列表分页大小与最大页数（固定常量） |
| 长命令轮询间隔 | 2.0s（钳制 1–30） | 固定常量 |
| `_GATEWAY_POLL_QPS` | 20 | 进程内网关令牌桶预算（固定常量） |
| `_DEFAULT_RUN_CMD_TIMEOUT_S` | 60 | 单条命令执行上限；按调用参数覆盖 |
| PTY 默认尺寸 | 50 行 × 200 列 | 无环境变量，终端默认尺寸 |

以上数值均**不再提供环境变量覆盖**，`.env.example` 也不再登记 AgentSphere 运行参数。

说明：`timeout` / `request_timeout` 以 Provider 配置为准；常量只作为缺省值与表单默认。

### 进程内状态上限与 429 冷却（第 59 轮补充）

| 值 | 五源类型 | 依据 |
|---|---|---|
| `_GATEWAY_STATE_MAX=64` | 明确业务要求 + 实测 | 单 worker 进程接入的 gateway 数受 provider 配置约束（单值实测）；64 覆盖多模板/账号轮换测试；上限触发时按最旧时间戳淘汰（等价 LRU），保证进程内状态有界、防 OOM |
| `_MAX_CACHE_ENTRIES=8` | 明确业务要求 + 实测 | SDK 模块每进程只加载一次（实测 1 代际）；8 覆盖测试/热重载与多模板场景；超限整体清空，防止缓存无界增长 |
| `_note_gateway_throttled` 冷却 5.0s | 既有仓库基线 + 明确业务要求 | 与 `_LONG_CMD_POLL_BACKOFF_MAX_S=8.0`、`_LONG_CMD_PROBE_TIMEOUT_S=15` 同族，取低于 8s 退避上限的 5s；满足 429 后快速恢复、不长期阻塞多会话的明确要求 |

