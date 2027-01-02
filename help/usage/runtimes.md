# 8. 运行时与引擎

## 引擎类型

| 引擎 | 说明 | 适用场景 |
|------|------|----------|
| opencode | OpenCode CLI，AI 编码助手 | Coding/Issue/QA Agent |
| hermes | Hermes Agent，支持 ACP 协议 | VOD/Chat/SRE Agent |
| codearts | 华为云 CodeArts CLI | 特定 CI/CD 场景 |

> hermes 引擎部署硬性约定：模型名必须与 key 所属网关 `/v1/models` 可用列表对齐
> （换 key/换网关须同步换模型名并自检），详见仓库内文档
> `docs/deployment/model-gateway-alignment.md`（Issue #2545）。

## Worker 管理

- 在 **Agent 运行时** 页面查看所有 Worker 设备和引擎状态
- 每个 Worker 可以运行多个引擎实例（如同时运行 opencode + hermes + codearts）
- Worker 自动注册并定期心跳上报（CPU/内存/磁盘/探活结果）
- 系统监控页面展示每个引擎的探活状态（CLI 测试对话延迟）

## Worker 任务目录解析与启动前预检

Worker 把 A2A 下发的逻辑任务目录统一解析为本机任务根，技能物化目录（`<cwd>/.skills`）与引擎启动 cwd 共用同一解析结果。解析优先级固定为：

1. 显式 `workspace_dir` 参数（内部调用）；
2. `DEVOPS_WORKSPACE_DIR`；
3. `CHAT_CWD_BASE`；
4. 默认 `~/grape-workspaces`。

`RUNTIME_CWD_PREFIX_MAP` 用于把历史逻辑前缀映射到本机目录，格式 `源前缀=目标前缀`，多项逗号分隔，显式映射优先于默认规则。macOS 接入示例：

```bash
export DEVOPS_WORKSPACE_DIR="$HOME/grape-workspaces"
export RUNTIME_CWD_PREFIX_MAP="/root=$HOME,/home/grape=$HOME"
```

引擎启动前会校验任务根与任务目录存在且可写、`.skills` 目录（已存在时）可写、已存在的 `SKILL.md` 可读；失败时任务在启动前失败，`failure_info` 带 `error_type` / `error_code` 为 `workspace_path` 或 `workspace_permission`，并携带 `root`、`expected`、`actual`、`original_exception` 等结构化字段，不再仅表现为 `ProcessKilled`。

## 指定引擎执行（场景节点 engine_runtime_ids）

在场景（流水线）的节点配置中，`engine_runtime_ids` 是**派发硬约束**：为某个 Agent 节点配置引擎 ID 列表后，该节点的任务只会派发给列表中的引擎（自建/专用 Worker 的"指定机器执行"能力）。

```json
{"id": "vod", "tag": "vod", "skill": "vod-cli", "mode": "emit", "next": "issue", "engine_runtime_ids": [17042]}
```

语义（Issue #653）：

- **已配置**（列表非空）：任务只允许被列表内引擎认领；列表内引擎全部离线/心跳超时/已注销时，任务**显式失败并给出原因**（含场景、Agent、引擎清单），不会回退到全局池 ECS。
- **未配置**（空列表或缺失）：保持全量广播——任务可被任意符合标签的在线引擎认领（存量行为不变）。
- 所有派发通道（issue 触发、A2A 交办、手动重派、智能推荐重派）行为一致。

### 严格模式开关（strict_scene_engines）

`configs/engine-selection.json`：

```json
{"strict_scene_engines": true}
```

- `true`（默认）：已配置节点候选为空时任务失败（宁失败不跑飞）。
- `false`：兼容旧语义——候选为空时回退全量广播，但每次回退都会输出告警日志（可审计）。依赖全局池兜底的存量场景可显式关闭。

### 不识别本机引擎（disable_recognize_local_engine，Issue #5294）

主控机自带的 CLI 引擎默认按「本机直连引擎」（`agent_runtimes.credential_id = 0`）被识别，
会进入引擎列表、设备视图、驾驶舱在线态与场景派发候选。若希望主控只作为调度面、不把本机
算力默认暴露给全部场景，用这个开关关掉该识别路径。

复用引擎域既有配置文件 `configs/engine-selection.json`（**不新增独立配置文件**），顶层键与
`enabled` 同级：

```json
{"disable_recognize_local_engine": true}
```

取值与生效：

| 取值 | 行为 |
|------|------|
| 缺键 / `false`（默认） | 识别本机引擎，行为与现状完全一致 |
| `true` / `"true"` / `1` / `"1"` / `on` | **不识别**本机引擎：不新建、不刷新 `credential_id=0` 行；引擎/运行时列表、Worker 设备视图、驾驶舱、场景引擎候选与派发候选均不含本机引擎 |

- 等价的环境变量（部署级，容器/进程环境注入即可）：`GRAPE_DISABLE_LOCAL_ENGINE`
  （`1/true/on/yes` 生效，`0/false/off/空` 不生效）。
- 两个入口的合并规则是「**任一为真即关闭**」：环境变量为真即关闭；环境变量为
  `0/false/off/空` 或未设置时**回落配置文件键**（配置键为真则仍关闭）。
- 生效方式：配置文件每次读取即生效（无需重启）；本机探活/落库属 10 分钟周期任务，
  下一轮探测自然收敛。容器环境变量变更需重启进程，建议变更后重启一次以统一口径。
- 存量数据：历史 `credential_id=0` 行**不删除、不改状态**（仅不再刷新），场景对它的既有绑定
  **保留**；派发时该引擎不在候选内，自动回退到 user/repo/global 其它候选；
  场景只绑了本机引擎且无其它候选时**显式失败并给出原因**（`strict_scene_engines` 默认严格），
  不会静默卡住，也不会静默换别的引擎。
- 派发兜底：`engine_id=0` 的自动选机（A2A 自动派发）与智能推荐的 opencode 广播池同样排除本机行；
  开关开启且全站只剩本机在线引擎时，任务**显式失败**而不是落池等认领（本机认领已停，等下去只会永停
  `queued`）。此类失败文案会点明 `disable_recognize_local_engine` 并提示改配 worker 引擎，
  不再笼统报「引擎全部离线 / 请配置本机引擎」。
- 手动重派：开关开启时不再「远端查不到就回退本机直连行」——重派选台只认 `credential_id > 0` 的远端引擎，
  选不到即 `runtime_id=0`（等待远端认领 / 由前端显式展示 `engine_unavailable`），并输出点名
  `disable_recognize_local_engine` 的告警；不会再触发本机 `direct` 直跑，也不会复活任务上旧的
  本机引擎绑定。
- 回退：把键改回 `false`（或删掉该键 / 移除环境变量）并重启即恢复识别；下一轮探活刷新既有行，
  场景绑定原样生效，无重复行、无状态残留。
- 仍需该机器的算力时：以 **worker 注册**方式接入（凭据行 `credential_id > 0`），
  与其它 Worker 设备同等对待——不识别本机引擎不影响 worker 注册链路。

已知边界（V1 刻意不覆盖）：Chat 会话里**手工钉住**过本机引擎历史 id 的存量配置不会被改写；
但未显式绑定的自动解析（`resolve_chat_engine` / `resolve_local_engine`）在开关开启后不再落到
本机引擎，会按本机 → 个人 → 仓库 → 全局的顺序落到其它候选。
