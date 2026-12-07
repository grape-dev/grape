# 15. grape 插件：把 grape 装进你自己的 Agent

grape 官方插件把 Grape 平台能力带进你的 Agent。两种形态按你使用的 Agent 二选一：

| 插件 | 适配对象 |
|---|---|
| **grape-kit**（`@grape-dev/grape-kit`） | 主流 Agent：opencode / workbuddy / codearts / officeace / dsh / codex / openclaw / hermes / atomcode / trae（10 个 `--target`） |
| **grape-dsh**（`@grape-dev/grape-dsh`） | dsh（DeepSeek Harness）的专门适配 |

> ⚠️ **凭据安全**：两种插件的 Token 都只在环境变量（`GRAPE_API_TOKEN` / `GRAPE_BASE_URL`）或 `~/.grape/config.json`（权限 600）中提供，不写入任何 Agent 配置文件明文区。

## grape-kit

面向 OpenCode / WorkBuddy / CodeArts / officeace / dsh / Codex / openclaw / Hermes / AtomCode / Trae 等 10 类主流 Agent（对应 10 个 `--target`，见下表）。装上后你的 Agent 获得 50 个工具：触发/等待流水线（A2A 唯一入口）、issue 全生命周期、事件回环、知识库与看板，其中 git 写回两件（`grape_git_credential` 换取本仓一次性 git 写回凭据、`grape_create_pull` 建立 PR）与自管理五件套（`grape_kit_version` / `grape_kit_check_update` / `grape_kit_upgrade` / `grape_kit_install` / `grape_kit_uninstall`，后三者只生成可复制命令、不执行任何变更）为近期增量数面；并支持**端云协同**——通过接管会话把云端 coding 节点原子让渡到你的 Agent 继续实施，完成后携带结构化产物交回平台，流水线链路保持完整：接管由 `grape_takeover_start` 发起，支持可选 `workspace` 入参（本机绝对路径），解析优先级 `workspace` > `bundle.workspace.cwd_hint` > `process.cwd()`，技能物化目录、脚本 `{{CWD}}` 与 `GRAPE_AUTH_FILE` 均按本地路径解析，返回体带 `workspace_effective`，与云端 `cwd_hint` 不一致时显式说明、不静默替换；洁净机器上用 `grape_git_credential` 以 `tko_` 凭据换取一次性本仓券（600 秒有效，仅覆盖本仓库 git 写回，过期需重新换券、不缓存），在工作区写 `GIT_ASKPASS`（权限 0600）后 `git push`，PR 由 `grape_create_pull` 建立。

**口令安装**——把这句粘贴给你的 Agent，它按 README 步骤完成安装与配置：

> 请阅读https://gitcode.com/grape-dev/grape-kit/blob/main/README.md，按照步骤为我安装并配置grape-kit
>
> 若上面的链接被 WAF 拦截（HTTP 418），换 raw 地址：https://raw.gitcode.com/grape-dev/grape-kit/raw/main/README.md

**npm 安装**（Node ≥ 20）：

```bash
npm i @grape-dev/grape-kit
```

安装后按 README 配置 `GRAPE_BASE_URL` / `GRAPE_API_TOKEN`（API Key 在 [WebUI 账户页](https://www.grapedev.cn/app/#account/profile) 生成）并选择目标 Agent `--target`。

### 各 Agent 安装差异（受支持宿主：10 个 `--target`）

| `--target` | 配置路径 | 格式 / 说明 |
|---|---|---|
| `opencode` | `~/.config/opencode/opencode.json(c)` | JSONC `mcp.grape` + skill 副本 |
| `workbuddy` | `~/.workbuddy/mcp.json` | JSON `mcpServers.grape-kit` + skill 副本（凭据只走环境变量） |
| `codearts` | `~/.codeartsdoer/codearts_cli.jsonc` | JSONC `mcp.grape-kit`，需在 IDE 内重启条目 |
| `officeace` | `~/.officeace/mcp.json` | 仅导入用清单（`mcpServers.grape-kit`） |
| `dsh` | `$DSH_HOME/profiles/web/cordis.patch.yml` | YAML 托管块 + skill 副本（MCP 最小路径，50 工具零改动复用；完整形态由 grape-dsh 承载，二者并存） |
| `codex` | `~/.codex/config.toml` | TOML `[mcp_servers.grape-kit]` + `[mcp_servers.grape-kit.env]` 子表；带标记托管块，保注释、幂等、装完重启会话 |
| `openclaw` | `~/.openclaw/openclaw.json` | JSON `mcp.servers`（兼容旧 `mcpServers`）；另保留 `openclaw plugins install clawhub:grape-kit@latest` 市场安装路径 |
| `hermes` | `~/.hermes/config.yaml` | YAML `mcp_servers` + `grape-remote` skill 副本落到 `~/.hermes/skills/`；Hermes 自带 MCP client，重启会话即加载 |
| `atomcode` | `~/.atomcode/mcp.json`（`ATOMCODE_HOME` 可覆盖） | JSON `mcpServers` |
| `trae` | `<项目>/.trae/mcp.json`（`GRAPE_TRAE_CONFIG` 覆盖） | JSON `mcpServers`；**仅项目级**：不进 `--target all`，当前目录 = `$HOME` 时安装/卸载直接拒绝，须在目标项目根目录单独 `--target trae` |

### 验证与排障

- `npx -y @grape-dev/grape-kit doctor --probe`：node 版本、服务端连通、50 工具逐项自检
- 安装后重启 Agent 会话生效；opencode 需重启当前会话
- 401 时先检查 Token 是否为**用户级 API Key**（`grape_` 前缀，WebUI 账户页生成）

详细工具面与版本历史见[源码仓库](https://gitcode.com/grape-dev/grape-kit)。

## grape-dsh

grape 插件对 dsh（DeepSeek Harness）的专门适配。随 dsh 获得 33 个 grape 工具——触发/等待流水线、issue 管理、端云协同接管——并可与 dsh 面板协作。注意与上表 grape-kit 的 `--target dsh` 是两条不同通道：后者以 MCP 最小路径把 grape-kit 的 50 工具零改动接入 dsh web profile，本节的 grape-dsh 原生适配承载完整形态，二者并存、口径不混写。

**口令安装**：

> 请阅读https://gitcode.com/grape-dev/grape-dsh/blob/main/README.md，按照步骤为我安装并配置grape-dsh

**npm 安装**：

```bash
npm i @grape-dev/grape-dsh
```

安装与配置步骤见[源码仓库](https://gitcode.com/grape-dev/grape-dsh)。

