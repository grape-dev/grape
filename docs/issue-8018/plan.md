# Issue #8018 Plan

## 接入点

1. `backends/agentsphere.py`
   - `AgentSphereSandbox(CloudSandboxBase)`：建箱/连接/销毁/续租/运行命令/文件读写列表/元数据；实现 streaming/PTY（`streaming_stdout`、`pty`/`interactive_stdin`）与分块长命令（`setsid` 独立会话 + 进程组超时 kill）；实现仓库 materialization（原地 `git init`/`fetch`/`checkout`、`GIT_ASKPASS` 凭据注入、保留已有工作区资产、暴露 `repo_dir`）；clone 目标优先走 Git 代理 + `gcred_` 一次性券，缺配置时回退直连；补齐 `skill_dir`/`upload_skill`/`repo_state`/`check_environment`，materialize 幂等快路径（已就绪则跳过 refetch）；能力声明补 `streaming_stdout`，重连后 `repo_dir` 探测，错误分类补 quota/transport；新增 PTY 会话与分块长命令，`run_cmd` 解包非零退出。
   - `AgentSphereProvider(CloudProviderBase)`：配置校验、健康检查、provider 级/模板级 `gateway_url` 与 `sandbox_url` 映射、SDK 懒加载与注入 seam。
   - `AgentSphereAdapter(E2BAdapterBase)`：`MANIFEST`（含 `config_schema` 与 `template_schema`）、`ui_schema`、配置解析/归一化/白名单校验、`health_check`/`list_templates`/`list_sandboxes`/`sandbox_metadata`/`kill_sandbox`/`probe_engines`。
   - 错误层级：`AgentSphereConfigError`/`AgentSphereSdkUnavailable`、`AgentSphereAuthError`、`AgentSphereTemplateError`、`AgentSphereTimeoutError`、`AgentSphereRuntimeError`，映射为 `health_check` reason。
2. `scripts/sandbox_manifest_drift.py`
   - `_FROZEN_PRIORITY` 登记 `agentsphere`（放在 cubesandbox/devbox 之后，不改变既有默认平台）。
3. 依赖
   - `pyproject.toml` 增加可选 extra `agentsphere`（`e2b==2.42.0`、`e2b-code-interpreter==2.9.1`）；requirements 以可选注释登记。
4. 测试
   - `tests/runtime/test_agentsphere.py`：自动发现/禁用开关、配置白名单/模板映射、mock E2B 生命周期、health/list/metadata、engine probe、五类错误分类、SDK 缺失、manager required/preferred 回归。
5. 凭据与配置通路
   - `git_proxy_base` 仅保留在 `MANIFEST.config_schema` 与 `_PROVIDER_FIELDS`/`known` 白名单中供旧配置读取，**不出现在 `ui_schema` 表单**（Grape 侧基础设施，默认读 `GRAPE_GIT_PROXY_BASE`）。
   - executor 在 `configure_repo` 前经 `git_credential_grant.issue_git_credential` 签发仓库绑定 `gcred_` 券并解析代理 base；代理模式剥离上游 VCS token，沙箱 `GIT_BOT_TOKEN` 为 `gcred_`。
6. 全局 Provider/Worker 管理面
   - 平台下拉、筛选从 `/api/settings/sandbox-platforms` 读取；`ProviderForm` 按 `ui_schema` 动态渲染 AgentSphere 字段。
   - `/api/settings/sandbox-platforms` 允许管理台 JWT 读取，兼容普通用户与 API Key。

## 回滚

- `GRAPESANDBOX_DISABLED_PLATFORMS=agentsphere` 或删除新增模块与冻结基线条目；无迁移、无回填。
## 管理面字段收口（2026-12-29，仅 AgentSphere；devbox/cubesandbox 保持原样）

- agentsphere：`git_proxy_base` 属于 Grape 侧基础设施（`GRAPE_GIT_PROXY_BASE`），从 Provider 表单移除；`secure` 默认关闭并在保存时拒绝 `true`（Gateway-ENVD 仅 HTTP）。

## E2B SDK 扩展收口（方案 B，2026-12-29）

- 原实现依赖华为 OBS 上的 `agentsphere_e2b_patch` wheel 注入
  `e2b-traffic-access-token`：公网制品、sha256 固定、`.pth` 全局自动导入、私有 API 耦合。
- 方案 B 把同一能力收进仓库模块 `_agentsphere_e2b_token.py`：只保留 traffic token 注入，
  通过「事前 prepare / 事中 scoped_class / 事后 verify」三阶段组合，仅 AgentSphere 客户端
  实例化作用域子类（官方 SDK 类不被全局猴补丁，其他沙箱后端无感知）；删除 wheel 依赖、OBS URL、`.pth` 与
  `AGENTSPHERE_E2B_PATCH_MODULE` 开关；官方依赖仅保留 e2b 与 e2b-code-interpreter。
- 验证：单测覆盖 create/connect 注入、幂等与 `traffic_headers()`；部署时在 worker venv
  卸载原 wheel，跑一次真实 create→run_cmd→file→pty 回归，确认无外部制品仍可用。
- **SDK 契约对齐（2026-12-30）**：修正 PTY 三元组解包、模板列表不支持语义、流式输出真实实现、沙箱级 stdin 显式报错，并删除 `_exited()` 死代码；Fake 测试改为真实 SDK 形状。

- 模板目录（2026-12-30）：e2b SDK 无 list API，改为“SDK 优先 + 控制面 `/v2/templates` 代理兜底”的 TemplateCatalog 策略；提取 `_agentsphere_control_plane.py`，MANIFEST 恢复 `list_templates`。

- 第三轮契约收口（2026-12-30）：配置文件拒绝 secure=true、engine_type 不猜、kill absent 语义统一、控制面 list 单次化并去重 gateway 目标。
