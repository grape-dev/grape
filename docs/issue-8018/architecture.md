# Issue #8018 AgentSphere 沙箱后端——整体架构（评审版 v2）

> 单提交 PR #5020（head 见远端分支最新提交）。
> 范围：只新增 AgentSphere 后端；`api.py`、`devbox.py`、`cubesandbox.py` 与 dev 逐字节一致；`cloud_base.py` 仅新增 11 行默认关闭的模板方法 hook。

## 1. 全局拓扑

```
┌────────────────────────────── Grape 控制面（server 进程） ─────────────────────────────┐
│  · Provider/Worker 注册表、ui_schema、模板表                                             │
│  · 任务入队、probe job 入队（DB）                                                        │
│  · 只读本地 DB；不直接调用 AgentSphere                                                   │
└───────────────────────────────┬─────────────────────────────────────────────────────────┘
                                │ HTTP（worker 出站 pull）
┌───────────────────────────────▼───────────────┐        ┌──────────────────────────────┐
│ cloud worker（CubeSandbox 集群 / 任意 worker） │        │ AgentSphere 云服务            │
│  · claim task / heartbeat / report            │        │ control plane: api_url        │
│  · claim_probe_job / report_probe_job         │◄──────►│ envd: gateway_url             │
│  · adapter.create/exec/pty/file/kill          │  SDK   │ 每沙箱 traffic token          │
│  · template refresh（从 server 拉）            │        └──────────────────────────────┘
└───────────────────────────────────────────────┘
```

- **所有 AgentSphere 调用都发生在 worker 进程**；server 只入队/读库/返回 schema。
- worker 与 server 之间只有出站请求（pull），server 不反向拨 worker。

## 2. 后端抽象层（三后端共用骨架）

```
PlatformAdapter (Protocol, api.py)
   └── E2BAdapterBase (cloud_base.py)
         ├── DevBoxAdapter       priority=100  sdk=devbox-sdk
         ├── CubeSandboxAdapter  priority=50   sdk=cubesandbox>=0.7
         └── AgentSphereAdapter  priority=150  sdk=e2b==2.42.0 + e2b-code-interpreter

CloudProviderBase (cloud_base.py)
   ├── DevBoxProvider
   ├── CubeSandboxProvider
   └── AgentSphereProvider      （只覆盖 _should_reraise(exc) 模板方法）

CloudSandboxBase (cloud_base.py)
   ├── DevBoxSandbox
   ├── CubeSandboxInstance
   └── AgentSphereSandbox（7 个 Mixin + GitProxyRepoConfigurer 能力）
```

AgentSphere 的职责拆分：

```
AgentSphereSandbox(
  _AgentSphereRepoMixin,        # 仓库物化、git proxy、gcred_ 一次性凭据、askpass
  _AgentSphereLifecycleMixin,   # create/connect/kill 状态机
  _AgentSphereStatusMixin,      # is_running / state
  _AgentSphereMetaMixin,        # sandbox_metadata
  _AgentSphereCommandMixin,     # run_command / run_cmd / stream_stdout
  _AgentSphereLongCmdMixin,     # 长命令轮询
  _AgentSphereFileMixin,        # 文件读写 / skill 上传
  CloudSandboxBase,
)
```

执行器/流对象：`AgentSphereExecHandle`、`_AgentSpherePtySession`、`AgentSphereTransport`。

## 3. 开闭原则边界

| 通用层 | 状态 | AgentSphere 的扩展点 |
|---|---|---|
| `cloud_base.py` | **仅 +11 行**：`_should_reraise(exc)` 默认 False | `AgentSphereProvider._should_reraise` 覆盖；其他后端零影响 |
| `api.py` | **与 dev 一致** | `_agentsphere_schema.py`：自己的 FormSchema/FormGroup/FormField（带 i18n key） |
| `_PROGRAMMING_BOUNDARY_ERRORS` | 通用层不定义 | `_agentsphere_common.py` 自持 |
| executor | 依赖抽象 | `isinstance(sandbox, GitProxyRepoConfigurer)` → `configure_git_proxy()` |
| devbox / cubesandbox | **与 dev 一致** | 无改动 |

### 3.1 扩展机制（两条小接口）

**能力 Protocol（替代鸭子类型 / 恢复 LSP）**

```python
# backends/git_proxy.py
@runtime_checkable
class GitProxyRepoConfigurer(Protocol):
    def configure_git_proxy(self, proxy_base: str, credential: str) -> None: ...

# executor：先能力钩子，再统一 configure_repo
if isinstance(sandbox, GitProxyRepoConfigurer):
    sandbox.configure_git_proxy(proxy_base, credential)
sandbox.configure_repo(repo_url=..., bot_token=..., work_branch=..., username=...)
```

AgentSphere 的 `configure_repo` 与基类签名完全一致；DevBox/Cube 不实现该 Protocol，收不到任何新参数。

**模板方法（消除 40 行复制）**

```python
# cloud_base.CloudProviderBase
def _should_reraise(self, exc): return False      # 默认保持历史语义
# health()/kill_sandbox() 的 except 分支：if self._should_reraise(e): raise

# AgentSphereProvider
def _should_reraise(self, exc):
    return isinstance(exc, _PROGRAMMING_BOUNDARY_ERRORS)
```

## 4. 关键流程

### 4.1 任务执行（worker pull）

```
server: 任务入队（DB）
worker: POST /api/runtime/runtimes/{rid}/tasks/claim        ──► 领到 task
        adapter.create_sandbox()                              ──► AgentSphere create
        executor 物化仓库（GitProxyRepoConfigurer → gcred_，仅 AgentSphere）
        engine ACP（transport：fifo → out.jsonl / err.log / exit_code）
        heartbeat / report_progress                            ──► 出站
        终态 report_result + kill sandbox
```

### 4.2 引擎探测（worker pull）

```
server: INSERT grape_t_sandbox_worker_jobs（probe job）
worker: POST claim_probe_job（platforms/capabilities/limit）
        adapter.probe_engines() → 建临时沙箱、跑探测、kill
        heartbeat_probe_job / report_probe_job                 ──► 出站
```

### 4.3 模板刷新

```
worker: client.get_templates()（server DB）→ _expand_templates → register runtimes
        _probe_job_loop 定期刷新，模板变更自动重注册
```

### 4.4 管理面

```
admin UI → GET /api/settings/sandbox-platforms → server 读 adapter.ui_schema()（本地）
admin UI → 模板/探测入口 → server 入队 worker_jobs（不直连 AgentSphere）
```

## 5. AgentSphere 内部模块

| 模块 | 职责 |
|---|---|
| `agentsphere.py` | Provider/Adapter/Sandbox/Mixin/ExecHandle/PTY |
| `_agentsphere_client.py` | SDK 懒加载、connection options、create/connect/list/kill、模板目录入口 |
| `_agentsphere_common.py` | 错误分类、HTTP 状态、固定常量、编程错误元组 |
| `_agentsphere_transport.py` | ACP 会话：启动、读流、退出判定（含 liveness 兜底）、清理 |
| `_agentsphere_long_cmd.py` | 长命令轮询、进度日志尾读、PID 文件与清理 |
| `_agentsphere_repo*.py` | 仓库物化、git proxy、askpass、凭据刷新 |
| `_agentsphere_e2b_token.py` | traffic token 扩展：`prepare()` / `scoped_class()` / `verify()` |
| `_agentsphere_control_plane.py` | 模板目录：`TemplateCatalog` 接口 + SDK 优先 / REST 代理兜底 |
| `_agentsphere_schema.py` | AgentSphere 专用表单 schema（i18n key），不污染通用 `api.py` |
| `git_proxy.py` | `GitProxyRepoConfigurer` 能力 Protocol（中性模块，供 executor 依赖） |

## 6. 认证与凭据

- Provider `api_key`：DB 加密存储，worker 侧解密后进 SDK 调用；
- 每沙箱 `traffic_access_token`：扩展在 SDK 加载时注入 envd headers（事前校验、事中派生子类、事后 verify）；
- 仓库：仅 `GitProxyRepoConfigurer` 后端拿一次性 `gcred_`，askpass 每次 Password 查询换新券；direct 模式剥离上游长期 VCS token；
- 审计：create/connect/kill/health/list/metadata 记 op/outcome/duration，不落凭据。

## 7. 生命周期与错误语义

- 错误分类：`config_missing` / `template_not_found` / `transport_error` / `runtime_error` / `quota_exceeded`；
- 编程错误：AgentSphere 通过 `_should_reraise` 直接上抛，不伪装成平台故障；其他后端保持“吞异常”；
- `kill`：SDK 404/`False` → absent（幂等成功，审计区分 killed/absent）；
- ACP：exit marker 丢失时用「进程存活 + 输出静默」兜底结束；
- 健康检查：基类统一算法 + AgentSphere 覆盖 hook，无复制代码。

## 8. 配置面

```
Provider: platform, api_url, api_key, gateway_url, secure(=false, 拒绝 true),
          timeout, request_timeout, max_sandboxes, templates[]
Template: template_id, engines[], gateway_url?, sandbox_url?
```

运行参数（分页/轮询/超时/令牌桶/ACP 阈值）全部为模块固定常量，不提供环境变量覆盖；`.env.example` 不登记 AgentSphere 参数。

## 9. 能力矩阵

| 能力 | DevBox | CubeSandbox | AgentSphere |
|---|---|---|---|
| create / kill / exec / file_io / health_check / probe_engines / list_templates | ✅ | ✅ | ✅ |
| PTY | ❌ | ✅ | ✅ |
| egress_control | ❌ | ✅ | ❌（平台不提供） |
| materializes_repo | ✅ | ❌ | ✅ |
| 一次性 git 凭据（gcred_） | ❌ | ❌ | ✅ |
| traffic token | ❌ | ❌ | ✅ |

DevBox/CubeSandbox 的能力集合由测试锁定，优化前后不变。

## 10. 验证与门禁

- `tests/runtime/test_agentsphere.py` 及管理面/契约/域边界回归通过；
- `check-arch.py`、`sandbox_manifest_drift.py`、`check-openapi-endpoints.py --require-baseline` PASS；
- 通用层 diff：`cloud_base.py` +11（hook），`api.py`/`devbox.py`/`cubesandbox.py` 为空；
- 真实沙箱：create / exec / file / PTY（真实字节、无 tuple 文本）/ kill 幂等 / 模板目录返回 ready 模板。

## 11. 评审关注点

1. **边界**：通用层是否还有 AgentSphere 专有逻辑（`cloud_base` 仅 11 行 hook，其余为 0）；
2. **pull 语义**：是否存在 server→worker 或 server→AgentSphere 调用（当前没有，仅 DB 入队）；
3. **能力声明**：MANIFEST 与实现一致（`list_templates` 接 REST 代理；无 `egress_control`）；
4. **LSP / ISP**：`configure_repo` 签名一致；能力用 `GitProxyRepoConfigurer` 表达；
5. **错误语义**：absent kill、编程错误上抛（hook）、ACP 兜底；
6. **测试**：Fake 与真实 e2b 2.42 一致（PTY tuple、kill False、`SandboxInfo.name`、connect 不按 sandbox_url 路由）。