# Hermes ACP 探针会话配合约定（Issue #6187，C 项）

> 本文件是 Grape 侧与 Hermes（ACP adapter）之间的**接口约定草案**，随 Issue #6187
> 的代码一同落地。修订权在 Hermes 侧与 Grape 运行域双方，任何字段口径变化先改本文件
> 再改代码（避免两侧按记忆实现、线上以 `-32602 unknown params` 互怼）。

## 1. 背景与目标

Grape 的引擎探活（`src/domains/runtime/engine/agent.py::_probe_hermes_acp_once`）
每轮会对 Hermes 发起真实会话对话（`initialize → session/resume|new → session/prompt "hi"`），
以端到端验证「协议层 + provider + 模型推理」可用。Hermes 把每次 `session/new` 当真实
会话落库（`sessions.created_source='acp'`），于是：

- 会话列表/选择器被 `Friendly greeting*` 占满（约 164 条/天，双驱动叠加）；
- `messages_fts` 被探针问候语污染，全文检索命中噪声；
- 每轮 prompt 触发一次 auxiliary `title_generation` LLM 调用（探针空转成本）。

Grape 侧已落地 A+B+D（会话复用/固定 cwd/降频），可把**新增会话行**压到 0；但
「同一会话内每轮一条 `hi` 消息」仍会进 `messages_fts` 与标题生成，这块**只有 Hermes
侧配合（本文件 C 项）才能治本**。

## 2. Grape 侧已做（供 Hermes 识别探针）

| 信号 | 值 | 稳定性 |
|---|---|---|
| `initialize.params.clientInfo.name` | `grape-probe` | 每轮固定（探针专用，不复用任务执行路径的 clientInfo） |
| `session/new` / `session/resume` 的 `cwd` | `<config_dir>/probe-workspace`（创建失败才回落 `/tmp/hermes-probe-*`） | 跨轮稳定（B 项），Hermes 可按 cwd 前缀识别「这台机器上的 Grape 探针目录」；目录按实例分（见下） |
| `mcpServers` | 恒为 `[]`（空数组，非 `{}`——传 `{}` 会 `-32602`） | 固定 |
| 会话 id 持久化 | `<config_dir>/state/probe-session.json`（按 cli 维度；桶内 `sessionId`/`fingerprint`/`updatedAt`） | 跨进程/重启稳定，稳态只有 1 个 id；文件按实例分（见下） |
| 请求序列 | `initialize` → `session/resume`（失败回落 `session/new`）→ `session/prompt` | 固定 |

**实例口径**：`config_dir` 是实例解析入口（`os_adapter.config_dir()`）——默认目录安装
落 `~/.grape`（root 安装落 `/etc/grape`），自定义 `--dir` 安装落 `<install>/etc`。因此
同一台机器、同一个 HOME 上跑多个 worker 时，各实例的状态文件与固定 cwd 互不相同，
既不串用会话，也不共用 cwd（不同 `HERMES_HOME` 下不会出现「A 的 id 在 B 不存在 → 每轮
回落 `session/new`」的静默失效）。Hermes 侧按 cwd 识别探针时，须把 cwd 视为**实例维度**
的稳定值，不能假设同机只有一份 `/probe-workspace`。

### 凭据/配置指纹与失效自愈

每个 cli 桶保存 `fingerprint` = SHA-256（cli_path + Hermes home + `config.yaml`/`.env`
原文 + 其中引用到的环境变量与常见 provider API key 的当前值）。判定口径：

- 指纹变化（模型 key/配置轮换）：探活前直接作废该桶，走 `session/new` 建新会话；
- `session/resume` 成功但 `session/prompt` 被拒（`admitted_turn_failed`，旧会话
  launch credentials 失效）：无指纹旧桶允许清桶并重试一次 `session/new`；
- 指纹匹配但 prompt 持续失败（provider 整体不可用）：保留现有会话并返回失败，
  不每轮新建会话（避免故障期间刷满 Hermes 会话列表）；
- 状态文件读-改-写经独立 `.lock` 文件的跨进程 flock 串行化，保存/删除共用同一
  原子写回函数，避免并发探针覆盖彼此的桶。

## 3. 请求 Hermes 侧配合（二选一，按实现成本取低）

### 方案 C1（推荐）：探针会话 ephemeral —— 不落库

`sessions`/`messages` 全不持久化，prompt 仍真实执行并返回 `PromptResponse`。

建议字段（任一 Hermes 已支持的口径即可，**以 Hermes 侧文档为准**）：

- `session/new` / `session/resume` 的 `params.ephemeral: true`；或
- `params._meta.grape.probe: true` / `params._meta.hermes.ephemeral: true`。

### 方案 C2：探针会话 `hidden=1` —— 落库但隐身

落库保留审计，但：不出现在会话列表/选择器、不参与 `messages_fts` 索引、
不触发 `title_generation`、不计入会话统计。

- 建议口径：`params._meta.hermes.hidden: true`（或 Hermes 现有 hidden 列的写入钩子）。

### 字段接入纪律（Grape 侧）

Grape **不会**先发未确认的字段：`-32602 unknown params` 会让探活直接判 fail，
反而更坏（先例：`mcpServers: {}` 报 `-32602`）。接入顺序固定为：

1. Hermes 侧在文档/实现中确认字段名与语义；
2. Grape 侧以 opt-in env（拟 `RUNTIME_PROBE_HERMES_EPHEMERAL=1`）灰度发送；
3. 灰度 24h 观测 `sessions` 新增为 0 且探活 ok 率不降，再转默认开启；
4. 同时把灰度结论回写本文件。

## 4. 降级矩阵（无 Hermes 配合时的边界）

| 组合 | `sessions` 新增 | 会话列表 `Friendly greeting*` | `messages_fts` 探针消息 | `title_generation` | 探活语义 |
|---|---|---|---|---|---|
| 现状（无 A/B/D） | ~164 条/天 | 每轮一条 | 持续污染 | 每轮触发 | ok/fail/refused |
| A（resume 复用） | 稳态 0 | 不再新增 | 仍每轮一条（同一会话） | 仍每轮触发 | 不变（resume 失败回落 new） |
| A+B（固定 cwd） | 稳态 0 | 不再新增 | 仍每轮一条 | 仍每轮触发 | 不变；Hermes 可按 cwd 识别探针 |
| A+B+D（1800s） | 稳态 0 | 不再新增 | 每轮一条，频率降至 1/30min | 频率降至 1/30min | 不变 |
| A+B+D+C | 稳态 0（或仅 1 条 hidden） | 不再新增（hidden 不进列表） | 无新增（ephemeral/hidden 不索引） | 不触发 | 不变 |

- 验收基线以「A+B+D 达成 `sessions` 新增 0 / 列表无新增」为准；`messages_fts` 与
  `title_generation` 的完全清零依赖 C，属 Hermes 侧待办，不在本仓单内。
- `/tmp/hermes-probe-*` 残留：固定目录后正常路径不再产生；仅实例配置目录不可写时回落临时目录，
  且仍在 `finally` 清理。

### 已知边界：复用会话的上下文随轮次增长

A 项的代价是**同一条会话被反复续接**：hermes 的 `session/resume` 会让每轮 prompt 携带
该会话已有历史（这正是续聊能力）。探针每轮只有 `hi` 与问候，单轮增量很小，但
`1800s` 间隔下仍按 48 轮/天累计——长跑数月后每轮 input token 会明显抬高。

- 本单不做自动轮换：Spec 的验收口径是「`sessions` 新增 0 / 稳态 1 条」，自动轮换会在
  轮换时刻产生新会话行，与验收口径冲突（属另一决策面，需 Spec 改口径后再做）；
- 运维缓解：删除 `<config_dir>/state/probe-session.json`（该实例的）即强制下一轮 `session/new` 重开
  （旧会话留在 Hermes 侧，可按下方运维单清理）；凭据/配置变化由上述指纹自动作废一次，无需手工删文件；
- 治本：C 项 ephemeral/hidden 落地后，上下文成本问题一并消解（探针会话不持久化）。

## 5. 非目标

- 不在本仓修改 Hermes upstream 代码；
- 不清理线上已产生的历史遗留 `Friendly greeting*` 会话（建议另提运维单，按
  `created_source='acp'` + 探针 `cwd` 前缀批量归档/删除）。