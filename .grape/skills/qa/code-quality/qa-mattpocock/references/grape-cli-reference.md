# grape CLI 参考基线（交叉验证用）

> 事实来源：本机 `grape 0.3.4` 的 `grape commands --all` 实列（533 条：会话可见 222 条 + `[user_only]` 311 条）+ 5 内置命令；契约快照 `v2.3.1rc1`（466 endpoints，`grape refresh` 首行）。
> 用途：skill-validator 交叉验证被检查 skill 的命令、参数、schema、不存在能力声明是否与事实基线一致。只读不修改。

---

## 1. CLI 总览

| 项 | 内容 |
|----|------|
| 入口 | `grape`（click 命令树） |
| 版本 | `0.3.4` |
| 契约快照 | `v2.3.1rc1`（466 endpoints） |
| 框架 | Python ≥3.10 / click ≥8.0 + httpx |
| 机制 | 读取契约 → 按 `operationId` 自动生成命令树 |
| 命令总数 | `grape commands --all` 实列 533 条（会话可见 222 + `[user_only]` 311）+ 5 内置 |
| 能力边界 | 查询类只读 / 创建更新类变更；变更类写请求带 `--json-out` 回读 |
| 认证三通道 | Bearer（默认）/ PRIVATE-TOKEN / access_token（query） |
| Token 优先级 | `--token` > 显式 `GRAPE_SESSION_TOKEN`（tk_；worker 启动可由 `GRAPE_AUTH_FILE` 归一导出）> `GRAPE_AUTH_FILE`（CLI 兼容文件回退）> `GRAPE_API_TOKEN`（grape_）> config.json |
| base_url 优先级 | `--base-url` > `GRAPE_BASE_URL` > `GRAPE_SERVER_URL` > config.json > localhost:8000 |

> 口径：命令存在性以 **`grape commands --all` 实列 + 5 内置白名单** 为唯一判据；`[user_only]` 标记表示会话级 `tk_` 不可用（需 `grape_` API Key 或 Web JWT），属权限差异，不得记作不存在。

---

## 2. 安装检查（grape CLI）

`grape` 通常预装；**未装/版本过低可自行安装**（见 `references/grape-cli-installation.md`）。使用前验证：

```bash
grape --version    # 确认安装（应 >= 0.3.2；本基线实测 0.3.4）
grape refresh      # 确认契约快照可达（首行 contract refreshed: v2.3.1rc1 (466 endpoints)）
grape commands     # 验证命令树可用
```

> ⚠️ grape 未安装且无法安装时，输出「任务无法完成的理由」，不 curl 直连 API。401 报错说明 token 失效。

---

## 3. 内置命令（5 个）

| 命令 | 用途 | 变更性 |
|------|------|--------|
| `grape refresh` | 强制重新拉取 OpenAPI 契约并缓存 | 只读 |
| `grape commands {pattern}` | 列出全部可调用契约命令，支持 pattern 过滤 | 只读 |
| `grape tasks wait --task-id {id} [--timeout=120] [--interval=3] [--json-out]` | 轮询任务直至终态 | 只读（轮询） |
| `grape git {args}` | 本地 git 透传 + 进程内凭据注入（仅 gitcode.com） | 取决于 git 子命令 |
| `grape doctor` | 环境自检（token 通道 / base_url / 代理 / 契约缓存 / CLI 版本；任一 FAIL 退出码 1） | 只读 |

> ⚠️ `grape api` 通用逃生舱已移除（不存在），契约未覆盖端点无 CLI 兜底。
> ⚠️ `grape commands` 输出空格分隔可调用形式（如 `tasks current`），可直接执行。

---

## 4. 契约命令清单（交叉验证相关分组的当前实列子集，109 条）

> ⚠️ 本文件为交叉验证基线，§4 列本技能相关分组的会话可见命令供核对被检查 skill 的命令是否存在；全量实列以 `grape commands --all` 为准（533 条），方法/路径/参数以 `grape {group} {verb} --help` 为准。

#### a2a（3）

`grape a2a base sha resolve` · `grape a2a handoff` · `grape a2a status`

#### events（2）

`grape events detail` · `grape events list`

#### git-repo（37）

`grape git-repo branches` · `grape git-repo checks list` · `grape git-repo commits` · `grape git-repo contents`
`grape git-repo contents root` · `grape git-repo issue artifacts clean` · `grape git-repo issues close` · `grape git-repo issues comments create`
`grape git-repo issues comments delete` · `grape git-repo issues comments get` · `grape git-repo issues comments list` · `grape git-repo issues comments update`
`grape git-repo issues create` · `grape git-repo issues get` · `grape git-repo issues list` · `grape git-repo issues update`
`grape git-repo labels create` · `grape git-repo labels list` · `grape git-repo milestones` · `grape git-repo milestones create`
`grape git-repo milestones update` · `grape git-repo pulls comments create` · `grape git-repo pulls comments delete` · `grape git-repo pulls comments list`
`grape git-repo pulls comments update` · `grape git-repo pulls create` · `grape git-repo pulls files` · `grape git-repo pulls get`
`grape git-repo pulls issues unlink` · `grape git-repo pulls list` · `grape git-repo pulls merge` · `grape git-repo pulls refresh`
`grape git-repo pulls update` · `grape git-repo repo` · `grape git-repo review materials` · `grape git-repo statuses list`
`grape git-repo tree`

#### issues（14）

`grape issues awaiting-input` · `grape issues create` · `grape issues detail` · `grape issues events`
`grape issues list` · `grape issues list attachments` · `grape issues mine` · `grape issues pending-review`
`grape issues pipeline` · `grape issues pr diagnosis` · `grape issues qa-conclusion` · `grape issues review-pass`
`grape issues review-reject` · `grape issues status get`

#### knowledge（4）

`grape knowledge detail` · `grape knowledge entry create` · `grape knowledge list` · `grape knowledge stats`

#### repos（7）

`grape repos connection get` · `grape repos git credential` · `grape repos managed` · `grape repos member`
`grape repos project info` · `grape repos sync` · `grape repos workspace`

#### scenes（17）

`grape scenes custom env detect` · `grape scenes custom env detect job` · `grape scenes detail` · `grape scenes engine status`
`grape scenes list` · `grape scenes market applied` · `grape scenes market categories` · `grape scenes market comments list`
`grape scenes market detail` · `grape scenes market experience check` · `grape scenes market list` · `grape scenes market practices`
`grape scenes plugins for agent` · `grape scenes skill scope audit` · `grape scenes skills for agent` · `grape scenes tag suggest`
`grape scenes with pipeline`

#### skills（19）

`grape skills agent stats` · `grape skills categories` · `grape skills comments list` · `grape skills detail`
`grape skills download` · `grape skills featured` · `grape skills files` · `grape skills list`
`grape skills package sub get` · `grape skills patch meta` · `grape skills related` · `grape skills search`
`grape skills stats` · `grape skills sub get` · `grape skills sub list` · `grape skills tag suggest`
`grape skills update` · `grape skills upload` · `grape skills versions`

#### tasks（6）

`grape tasks commit binding read` · `grape tasks commit binding write` · `grape tasks complete` · `grape tasks current`
`grape tasks notify` · `grape tasks preflight`

> ⚠️ 命令名以本清单与 `grape commands --all` 实列为准；`tasks wait` 属 §3 内置命令而非契约命令；失效命令已按现行契约裁剪。

---

## 5. 参数规则（验证重点）

> 创建类命令（`issues create` / `pulls create` / `comments create` / `labels create` / `skills upload`）先查重（dedup），幂等/readback 判据以 `changed:false` / `already:true` 为准，写请求统一带 `--json-out` 回读。

### 5.1 通用参数模式
| 来源 | CLI 映射 | 必填 | 说明 |
|------|----------|------|------|
| path 参数 | `--{name}` | **必填** | URL 路径替换 |
| query 参数 | `--{name}` | 可选 | 空值自动丢弃 |
| requestBody（JSON） | `--json '{JSON}'` / `--json-file {path}` | 有 body 时必填 | 非法报错 |
| requestBody（multipart） | `--file {path}` | 上传类必填 | multipart/form-data |
| 机器可读输出 | `--json-out` | 可选 | 单行 JSON，省 30-50% token |
| contents 解码 | `--raw` | 可选 | 直接输出解码内容 |

### 5.2 命名规则
- **path 参数用下划线名**：`--task_id` `--skill_id` `--per_page` `--issue_number` `--knowledge_id` `--conv_id` `--repo_name` `--sub_name` `--pkg_id`
- **内置 wait 参数用连字符名**：`--task-id` `--timeout` `--interval`
- **integer 类型**：`--number`/`--task_id`/`--seq`/`--skill_id` 传数字值
- **占位符**：统一花括号 `{owner}` `{repo}` `{n}` 格式，不用尖括号形式。

---

## 6. requestBody Schema 清单（§3.5 交叉验证基准）

> `issues create` body 另有自由字段；字段存在性以 `--help` Body fields 为准。

| Body schema | 使用命令 | 必填 | 可选字段 |
|-------------|---------|------|---------|
| `IssueCreateBody` | `git-repo issues create` | `title` | `body=""`, `assignee=""`, `allow_cross_issue=false` |
| `IssueUpdateBody` | `git-repo issues update` | — | `labels`, `assignee`, `milestone_id=0`, `state`, `body`, `allow_cross_issue` |
| `CommentBody` | `git-repo issues/pulls comments create` | `body` | `allow_cross_issue=false`, `allow_platform_fallback` |
| `LabelCreateBody` | `git-repo labels create` | `name` | `color="#d73a4a"` |
| `PRCreateBody` | `git-repo pulls create` | — | `title=""`, `head=""`, `base=""`, `body=""`, `related_issue_nums=[]`, `auto_close_issues=false`, `prune_source_branch=true` |
| `PRUpdateBody` | `git-repo pulls update` | — | `title=""`, `body=""`, `labels`, `state=""` |
| `A2AHandoffBody` | `a2a handoff` | — | `agent=""`, `payload={}`, `idempotency_key`, `queue`, `force`, `source_event_seq` |
| `TaskSelfCompleteBody` | `tasks complete` | — | `task_id`, `session_id`, `result_text`, `next_step`, `actions=[]`, `conclusion`, `artifacts=[]`, `issue_summary`, `issue_number`, `node`, `overwrite` |
| multipart | `skills upload` | `--file` | 表单字段 |

> ⚠️ `tasks status` / `tasks clarify` 等旧 body schema 在当前契约已不存在，不得再登记。

---

## 7. 不存在的能力（防幻觉边界）

| 能力 | 说明 |
|------|------|
| 仓库创建/删除 | 仅 USER/ALL 实列：`repos create` 与 `repos remove` 标 `[user_only]`（需 `grape_`/Web JWT，会话 tk_ 403）；无仓库删除别名命令 |
| 任务删除/关闭 | 无任务删除或关闭命令（任务收尾用 `tasks complete`；Issue 关单用 `git-repo issues close`） |
| 知识上传 | 无 `knowledge upload`（仅 `knowledge entry create` 条目创建） |
| Issue/PR 删除 | 无 issues delete / pulls delete |
| 分支创建/删除 | 无 branches create / branches delete |
| `grape api` 逃生舱 | 已移除（不存在） |
| 旧 tasks 命令族 | `tasks start` / `tasks status` / `tasks close` / `tasks clarify` / `tasks clarifications` / `tasks mine` / `tasks repo all` 当前均不存在；任务上下文用 `tasks current`，轮询用 `tasks wait` |
| `issues clarify` | 标 `[user_only]`（会话 tk_ 403，需 `grape_`/Web JWT）；Agent 置待澄清用 `issues awaiting-input` |
| `skills delete` | 标 `[user_only]`（需 `grape_`/Web JWT）；`skills upload` 会话可见 |
| 流式输出 | 全部 JSON 一次性输出，无 SSE |
| 交互式提示 | 缺 token 直接报错，无 prompt |
| Token 管理 | 无 CLI 子命令创建/吊销/刷新 token |
| 配置初始化 | 无 `grape init`/`grape config` |

> ⚠️ `repos create`、`repos remove`、`issues clarify`、`skills delete` 属 `[user_only]` 实列能力，**不得**列为不存在；`skills upload`、`a2a status` 会话可见。

---

## 8. 退出码与认证

**退出码**：0 成功 · 1 通用错误 · 2 用法错误 · ≥400 HTTP 透传 · 130 Ctrl+C · git 退出码透传

**认证**：`$GRAPE_SESSION_TOKEN` 服务端注入自动读取；`$GRAPE_SERVER_URL` 服务端注入；token 任务级临时；`GRAPE_CLI_MODE`（WORKER/USER/ALL）过滤可见命令；grape 未安装且无法安装时输出「任务无法完成」理由，不 curl 直连。

**命令验证**：`grape commands {关键词}` 或 `grape {group} {verb} --help`。