# Issue #8018 Spec — AgentSphere 云沙箱后端

## Objective

新增 `platform=agentsphere` 云沙箱后端，经 Python E2B SDK（`e2b==2.42.0`、`e2b-code-interpreter==2.9.1`，按需加载 AgentSphere 补丁）接入，沿用 `backends/__init__.py` 自动发现与 `cloud_base.py` 的 `CloudSandboxBase`/`CloudProviderBase`/`E2BAdapterBase` 范式（参考 `devbox.py`）。

## Scope

### In

- 新增 `src/domains/runtime/agents/sandbox/backends/agentsphere.py`，导出 `PROVIDER`/`ADAPTER`，`ADAPTER.platform == "agentsphere"`。
- Provider 配置字段与白名单：`platform`、`api_url`、`api_key`（加密存储）、`gateway_url`、`secure`、`max_sandboxes`、`timeout`、`request_timeout`、`git_proxy_base`；模板级 `template_id`、`engines`（暂预留）、预留 `gateway_url`/`sandbox_url` 映射。其中 `git_proxy_base` 属于 Grape 侧基础设施（默认读环境变量 `GRAPE_GIT_PROXY_BASE`，可显式覆盖），**不出现在 Provider 表单**——它不是 AgentSphere 平台凭据字段。
- `secure` 对 AgentSphere 默认 `false` 且在 `validate_extra_config` 中**拒绝 `true`**：该平台 Gateway-ENVD 仅支持 HTTP，默认/允许 `true` 只会在运行时表现为 `transport_error`；表单字段带说明文案，保存时即报错，属于该平台约束下的显式取舍。配置校验和创建沙箱时若检测到 `http://` 网关仍配 `secure=true` 会输出 `[agentsphere] gateway_url uses http:// while secure=true ...` 告警，避免仅以 `transport_error` 暴露。
- 首批对外接口/能力：`create`、`connect`、`kill`、`run_cmd`、文件读写/列表、`list_templates`、`list_sandboxes`、`metadata`、`health_check`、engine probe。
- `MANIFEST.capabilities` 使用 `scripts/sandbox_manifest_drift.py` 的 `ALLOWED_CAPABILITIES` 沙箱能力词表（`create`、`kill`、`exec`、`pty`、`file_io`、`list_templates`、`health_check`、`probe_engines`）；`connect`、`list_sandboxes`、`metadata` 是 provider/sandbox 方法接口，不属于该词表，文档不将它们声明为 manifest capability。
- 同一 `sandbox_id` 可重新 `connect`；不做跨任务复用；声明 `streaming_stdout` 与 `pty`（`interactive_stdin`、`supports_long_cmd`），实现见下文交互与长命令与契约修正。
- **范围扩展（2026-12-26）**：支持仓库 materialization，`materializes_repo=true`。AgentSphere 沙箱在已有 `/home/user/repo` 工作区中原地初始化/抓取任务分支，使用 `GIT_ASKPASS` 注入凭据，保留已有 `.project-info`/`.skills`/`.knowledge` 资产，并将 `repo_dir` 暴露给 Coding/QA 节点。
- **工作区接口补齐（2026-12-28）**：`skill_dir` 指向 `repo_dir/.skills`（与 `.git/info/exclude` 一致），实现 `upload_skill()`（`curl -f` + zip 魔数校验 + `unzip`/`python3 -m zipfile` 回退）、`repo_state()`/`_is_repo_cloned()`（`cloned|empty|unknown`）与 `check_environment()`（git 缺失 fail-closed，可选工具仅告警），与 devbox/cubesandbox 契约一致。
- **交互与长命令（2026-12-28）**：实现 `pty_create()`（`sandbox.pty.create` + `ExecSession` 包装，`stdin`/`resize`/`kill` 走 pty 模块 API）、`supports_pty=true`、MANIFEST 声明 `pty`；实现分块 `run_long_cmd()`（独立会话 `setsid` 启动并写 PID/PGID，标记文件轮询，超时对进程组 TERM→KILL 并清理，返回 `-1` + 日志尾部），`supports_long_cmd=true`；`run_cmd` 与 `ExecHandle.wait`/PTY `wait` 统一解包 SDK `CommandExitException` 为 `(exit_code, output)`。轮询间隔固定 2s（模块常量，钳制在 1–30s），超时文案输出实际耗时 `time.monotonic()`。
- **契约修正（2026-12-28）**：`capabilities` 增加 `streaming_stdout`（`ExecHandle` 已支持流式）；`repo_dir` 在 `connect_sandbox()` 重连后按沙箱内 `.git` 探测，不再返回空；错误分类补充 `quota_exceeded`（429/限流）与 `transport_error`（5xx/连接类）。
- **克隆通路（2026-12-28）**：优先经 Grape Git 代理 `/api/git-proxy/{owner}/{repo}.git` 克隆，沙箱内只持有仓库绑定的 `gcred_` 一次性凭据（TTL 上限 15 分钟），上游 VCS token 不出网；代理 base 来自 provider 配置 `git_proxy_base`（保留在 schema/白名单供旧配置读取，不出现在管理面表单）或环境变量 `GRAPE_GIT_PROXY_BASE`。executor 在仓库 materialization 前签发仓库绑定 `gcred_` 券，并经 `GitProxyRepoConfigurer.configure_git_proxy(proxy_base, credential)` 传入（仅实现该 Protocol 的后端生效；devbox/cubesandbox 保持直连与原有 VCS token 环境不变），代理模式下沙箱进程环境 `GIT_BOT_TOKEN` 为 `gcred_` 且剥离上游 VCS token。两者缺一时回退直连并在日志标注原因，保持向后兼容。
- **凭据持久化与刷新（2026-12-28）**：仅代理模式且持有 `gcred_` 时在沙箱 `/home/user/.grape/` 写入 600 权限初始券文件与 askpass 脚本并设置 global `core.askpass`；askpass 每次 Password 查询携带会话 token 调用 `/api/repos/{provider}:{owner}/{repo}/git-credential?one_shot=true` 换取新的 `gcred_`（默认 TTL 600s，任务终态吊销），换取失败回退初始券。direct 回退不落盘任何上游长期 VCS token，agent 交付走既有 CLI 会话凭据通道；ACP 主链路在代理模式下同样剥离上游 VCS token 并设置 `GIT_BOT_TOKEN=gcred_`。
- 失败语义沿用现有 `sandbox_mode`：`required` fail-closed，`preferred` 走现有 manager 降级；失败分类为配置缺失、认证失败、模板不存在/未就绪、超时、运行错误。
- 可选依赖写入 `pyproject.toml` 与 requirements 注释；mock/fake E2B 单测覆盖能力、仓库 materialization 与错误路径。
- 全局 Worker 管理面从 `/api/settings/sandbox-platforms` 读取平台和 `ui_schema`；`ProviderForm` 动态渲染平台字段并写入 `extra_config`，平台下拉与筛选不再硬编码。

### Out

- allowOut/denyOut、volumeMounts、autoResume、mcp、egressProxy、fork、snapshot、metrics、update template；独立 provider 框架；硬编码平台配额。

## Acceptance Criteria

- `platform=agentsphere` 可配置并经自动发现注册，白名单与字段校验齐全。
- mock/fake 单测覆盖 create/connect/kill、run_cmd、文件操作、list_templates/list_sandboxes、metadata、health_check、engine probe。
- mock/fake 单测覆盖仓库 materialization：分支抓取、askpass 凭据注入、已有工作区资产保留、失败可诊断。
- 错误路径覆盖配置缺失、认证失败、模板不存在/未就绪、超时、运行错误，分类可诊断；required/preferred 语义正确且不回落 cubesandbox。
- 既有 sandbox 测试与 MANIFEST drift 守卫通过。
- 全局 Provider/Worker 管理面可选择 AgentSphere，创建/编辑表单能展示并提交 `gateway_url`、`secure` 等平台字段。
- 单元测试只使用 mock/fake，不包含真实凭据、资源 ID、内网地址；真实云 E2E 在开发环境单独验证，凭据不进入仓库。

## E2B SDK 扩展：traffic access token 注入（方案 B，2026-12-29）

**背景**：AgentSphere 对官方 E2B SDK 做了扩展——创建/连接沙箱的响应里带
`traffic_access_token`，后续所有 envd（数据面）请求必须携带
`e2b-traffic-access-token` 头。官方 `e2b==2.42.0` 会把 token 传进
`Sandbox(...)`，但不会写进 envd 连接头，也没有公开的“额外 envd 头”入口。

**决策（方案 B）**：保留补丁能力，但把它收进本仓库，不再依赖外部公网制品。

- 实现：`src/domains/runtime/agents/sandbox/backends/_agentsphere_e2b_token.py`
  （约 140 行，MIT 授权、本仓库代码），是 **AgentSphere 自己的组合层**，按
  「事前 / 事中 / 事后」三阶段组织：

  | 阶段 | API | 职责 |
  |---|---|---|
  | 事前 | `extension(sdk).prepare()` | 校验 SDK surface（无 `Sandbox` → `sdk_missing`），构建并缓存作用域子类，记录诊断 |
  | 事中 | `scoped_class()` | 客户端用该子类执行 `create`/`connect`；子类 `__init__` 在 SDK 构建 envd 客户端**之前**把 `traffic_access_token` 写入 `_ConnectionConfig__extra_sandbox_headers` |
  | 事后 | `verify(sandbox)` / `traffic_headers()` | 网关下发了令牌却没落到连接头 → `AgentSphereExtensionError` 快速失败；网关未下发则 debug 记录；同时给自建 HTTP 提供 `traffic_headers()` |

  设计模式：整体是 **Template Method（三阶段生命周期）+ Factory Method（返回作用域子类）+
  Proxy/Decorator（子类承担注入）**，客户端通过 **Strategy/依赖注入** 消费扩展接口——
  `AgentSphereProvider._get_client()` 作为组合根传入 `extension_factory`，客户端只依赖
  `prepare / scoped_class / verify` 三个方法，不感知 AgentSphere 的注入细节。

  为什么「事中」必须留在构造器里：官方 SDK 在 `Sandbox.__init__` 内就执行
  `get_envd_api(connection_config)` 并构建 Filesystem/Commands/Pty，事后再改连接配置已经太晚；
  子类（而非全局猴补丁）是唯一能把注入点放到 envd 客户端构建之前、又不污染官方类的方式。
  这也是为什么没有采用 Interceptor/Middleware 模式：SDK 不提供请求拦截钩子，构造期代理是等价的
  最小落点。
- 隔离性：只有 AgentSphere 客户端（`_agentsphere_client._sandbox_cls()`）实例化该子类；
  官方 `e2b` 类不被全局猴补丁，DevBox / CubeSandbox 等其他后端即使同进程运行也感知不到；
  也不再读取 `AGENTSPHERE_E2B_PATCH_MODULE` 覆盖开关、没有 `.pth` 启动钩子。
- 生效校验：`_ensure_agentsphere_extension()` 只校验模块可导入；子类按 base 类缓存，
  `is_installed()` 表示本进程已构建过作用域子类。
- 依赖：`pyproject.toml` / `requirements*.txt` / MANIFEST 只保留
  `e2b==2.42.0` 与 `e2b-code-interpreter==2.9.1`；原 OBS wheel URL、sha256 固定与
  “迁入内部制品库”的计划条目一并删除。
- 范围：只实现 traffic token 注入。原 wheel 里的模板构建扩展
  （`network_configuration`/`invoke`/`env_vars`/`alias`/`gateway_id`/`arch`/`delete_build`）
  本后端未使用，明确不实现，避免把不需要的私有 API 面搬进仓库。
- 可诊断：`is_installed()` 暴露补丁状态；连接配置缺扩展头字段时打 warning；
  `sdk_missing` 的语义收窄为“官方 e2b SDK 未安装”，不再混入补丁缺失。
- 风险与回归：依赖 SDK 私有字段 `_ConnectionConfig__extra_sandbox_headers`。
  升级 E2B 时必须跑 `tests/runtime/test_agentsphere.py` 的 token 注入用例，并做一次
  真实联调（create → run_cmd → file → pty）；字段消失时会明确 warning 而不是静默失败。
- 为什么不用“内置 wheel/内部制品库”：仓库内模块没有额外制品与网络依赖、离线可装、
  无全局导入副作用，且代码可被评审与测试直接覆盖；代价只是上述私有字段耦合，由测试锁定。

### ACP 会话结束判定（AgentSphere，2026-12-29 修订）

实测：`hermes acp` 正常退出后，AgentSphere 平台会回收整条命令的进程组，启动命令尾部的
`echo $? > exit_code` 可能来不及执行；worker 若只等待 exit marker 会永久轮询，任务停在
`running`、流水线不再推进（issue #41 的 vod/issue 两个任务均复现）。

因此传输层增加「进程存活 + 输出静默」兜底判定：

- 每次增量轮询同时探测 `kill -0 <handle.pid>`，输出 `__ALIVE__` / `__DEAD__` 标记；
- 连续 `_ACP_DEAD_GRACE_POLLS`（2）次轮询出现「进程已消失、无新输出、且无 exit marker」时，
  判定会话结束（置 `exit_inferred` 并打 warning），向上抛 `TransportClosed` 让任务正常收口；
- 进程仍存活时**绝不**推断关闭，避免长工具调用（无输出期间）被误判为结束。

该兜底只作用于 AgentSphere 传输层，DevBox/CubeSandbox 的既有 exit marker 语义不变。

### SDK 契约对齐（e2b 2.42.0，2026-12-30）

对照真实 SDK 源码修正 4 处「只在 Fake 下成立」的实现偏差，并清理 1 处死代码：

- **PTY 迭代**：`CommandHandle.__iter__` 产出 `(stdout, stderr, pty)` 三元组
  （`PtyOutput = bytes`）。`_AgentSpherePtySession.__iter__` 改为按事件解包取原始字节；
  真实沙箱验证 `echo pty-ok` 的输出是含 ANSI 控制符的真实终端字节，
  不再出现 `(None, None, PtyOutput(...))` 文本。
- **模板扫描**：e2b 2.42.0 SDK 无 `list_templates`，但 AgentSphere 控制面提供
  `GET {api_url}/v2/templates`（`X-API-KEY`）。能力收敛为 `TemplateCatalog` 策略：
  SDK 一旦提供无参 `list_templates` 自动优先，否则由控制面 REST 代理提供；MANIFEST
  保留 `list_templates`（见“模板目录”一节）。
- **流式输出**：`CommandHandle` 没有 `stream_stdout`，改为迭代 SDK 事件流逐条 yield stdout，
  让执行器的「最后输出时间」随输出刷新，避免长静默命令被 silent-window 误杀；
  `STREAMING_STDOUT` 能力声明与实现一致。
- **沙箱级 stdin**：e2b `commands.send_stdin(pid, data)` / `close_stdin(pid)` 需要 pid，
  沙箱级接口不再以错误签名调用 SDK，改为显式 `AgentSphereRuntimeError`，
  并指向 exec handle / PTY session 的 stdin。
- **死代码**：删除 `_agentsphere_transport._exited()`（完成判定统一走 `_read_new` 的 marker 探测）。

回归方式：`tests/runtime/test_agentsphere.py` 的 Fake 已改为真实 SDK 形状
（三元组迭代、无 `stream_stdout`、`send_stdin(pid, data)`），并新增 3 个定向用例；
真实沙箱 PTY 联调（create → send `echo pty-ok` → 读取原始字节）通过。

### SDK 契约对齐（第二轮，2026-12-30）

继续对照真实 e2b 2.42.0 修正 5 处 Fake 掩盖的行为差异：

- **前台 `run_command` 非零退出**：SDK 前台路径内部走 `wait(check=True)`，非零退出抛
  `CommandExitException`。改为用 `_exit_exception_result()` 解包成 `CommandResult` 返回，
  与 `run_cmd` / `ExecHandle.wait` 的 `(exit_code, output)` 契约一致。
- **多模板 gateway 路由**：SDK `connect` 的控制面只用 `api_url/api_key`，`sandbox_url` 仅覆盖
  envd 地址，因此跨 gateway 的模板无法靠 connect 探测区分。`connect` 在未显式给
  `template_id` 且模板映射到多个 gateway 时直接报 `config_missing`，避免把 envd 固定到错误网关。
- **沙箱列表字段**：真实 `SandboxInfo` 的模板名在 `name` 字段，无 `engine_type`。列表映射改用
  `name`，`engine_type` 由 provider `templates` 配置按 `template_id` 反查补齐。
- **kill 幂等**：SDK `Sandbox.kill()` 对已消失沙箱返回 `False`（404）。`_kill_with_handle`
  把 `False` 视为「已不存在」的成功（审计记录 `absent`），与 `kill_sandbox` 的 absent 语义一致。
- **secure 默认值**：`normalize_db_config` / `parse_config_file` 未落默认值，客户端缺省却是
  `True`，违反「网关仅 HTTP、默认 secure=false」的规格。三处统一为 `False`，DB/配置文件路径
  不再绕过校验。

回归：Fake 已按真实 SDK 形状调整（前台非零退出抛异常、`kill()` 可返回 `False`、
`SandboxInfo.name`），新增 3 个定向用例；全量门禁 153 passed + check-arch PASS。

### 模板目录：SDK 优先、控制面代理兜底（2026-12-30）

e2b 2.42.0 没有模板列表 API（`Template` 只有 build / get_tags 等），但
AgentSphere 控制面提供 `GET {api_url}/v2/templates`（`X-API-KEY`，实测 200）。
为避免把“SDK 不支持”误判成“平台不支持”，能力收敛为一个策略接口：

- `TemplateCatalog.list_templates()`；
- `SdkTemplateCatalog`：SDK 一旦提供 `Sandbox.list_templates` / `Template.list`，
  `build_template_catalog()` 自动选中，无需改调用点；
- `ControlPlaneCatalog`：当前实现，直连控制面 REST，把
  `templateID/names/buildStatus/gatewayID/cpuCount/memoryMB/diskSizeMB` 归一为
  `template_id/name/aliases/status/gateway_id/cpu_count/memory_mb/disk_size_mb`。

组合根在 `AgentSphereClient`（可注入 `template_catalog_factory`），MANIFEST 恢复
`list_templates` 能力；管理台模板下拉可直接消费该目录。实测可返回
平台模板目录中的 ready 模板。

### SDK 契约对齐（第三轮，2026-12-30）

按真实 e2b 2.42.0 / 控制面语义收口最后 4 处边界：

- **配置文件拒绝 `secure=true`**：`parse_config_file` 此前只补默认 `false`，显式
  `secure=true` 可绕过表单校验；现在与 `validate_extra_config` 同口径直接报错。
- **`engine_type` 不猜**：列表映射优先读沙箱 metadata；配置反查仅在模板恰好配置
  一个引擎时回填，多引擎/空配置一律留空，避免拼出 `hermes,opencode` 这类伪值。
- **kill 幂等语义统一**：`Sandbox.kill()`/`Sandbox.kill(id)` 返回 `False`（404）时，
  client 返回 `None`（absent），provider 记审计 `absent` 并返回成功；`killed` 与
  `absent` 在审计里可区分，不再把 absent 记成失败。
- **控制面调用单次化**：`Sandbox.list` 是账号级控制面调用，`sandbox_url` 只决定
  envd 地址，不参与列表/connect 路由；`list_sandboxes` 改为一次调用，
  metadata/kill 按 `(gateway_url, sandbox_url)` 去重后遍历，去掉“逐模板探测”的假路由。

同步把 `GatewayFakeE2B` 的 `list/connect/get_info` 改为忽略 `sandbox_url`（与真实
SDK 一致），新增 secure 拒绝、`engine_type` 单引擎/metadata、absent kill 三个用例。

### 变更范围（2026-12-30）

本 PR 只新增 AgentSphere 后端，并遵守开闭原则：`api.py`、`devbox.py`、`cubesandbox.py` 与 dev 基线**逐字节一致**；`cloud_base.py` 仅新增默认 `False` 的 `_should_reraise(exc)` 模板方法 hook（11 行），其他后端行为不变。

AgentSphere 的扩展全部落在自己的子类/模块里：

- `AgentSphereSandbox` 实现 `GitProxyRepoConfigurer` Protocol（`configure_git_proxy(proxy_base, credential)`），`configure_repo` 与基类签名完全一致（LSP）；
- 基类新增 `_should_reraise(exc)` Template Method hook（默认 `False`，其他后端行为不变），AgentSphere 只覆盖该 hook 即获得“编程错误直抛”，不再复制 `health()/kill_sandbox()`；
- `_agentsphere_schema.py` 提供带 i18n key 的 FormSchema（`to_dict()` 形状与通用版一致），`api.py` 不加字段；
- `_PROGRAMMING_BOUNDARY_ERRORS` 在 `_agentsphere_common.py` 自持一份；
- executor 只按 `isinstance(sandbox, GitProxyRepoConfigurer)` 调用 `configure_git_proxy()`，其他后端不实现该 Protocol，连新关键字都不会收到。
