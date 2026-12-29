# 5. Agent 执行环境变量

> Grape 将任务调度给不同类型的 Agent（VOD / Issue / Coding / QA / SRE / Chat）时，
> 会在 Agent 的**执行环境**中注入一组环境变量（`env`），供 Skill 脚本 / Agent 读取。
> 本页汇总这些变量的**来源、语义、适用 Agent 类型**，方便开发者编写 Skill 时正确使用。

## 注入链路概览

```
GitCode 事件（Issue/PR/评论）
   → webhook → event_pipeline（_execute_agent）组装 env_extra
   → enqueue_task 落 agent_tasks.env_extra（JSON 列）
   → Worker claim 任务 → stream_agent/_stream_runtime_async
   → 引擎 get_env（opencode/codearts/hermes 基础环境）
   → env_extra.update() / _assemble_env()（token 互斥注入）
   → Skill 进程内可 printenv 读取
```

- **env_extra**：任务级注入（主控端组装，见 `event_pipeline.py` / `service.py`）
- **引擎 get_env**：引擎侧基础环境（`opencode.py` / `codearts.py` / `hermes.py` / `codex.py`）
- **_assemble_env**：GitCode/GitHub token 互斥注入（`agent/executor.py`）

## 核心注入变量总表

| 环境变量 | 语义 | 适用 Agent | 注入来源 |
|----------|------|-----------|----------|
| `GRAPE_SERVER_URL` | **主控业务 API 基址**（issues / git-repo 等全量端点，skill 调业务 API / `grape` 业务命令用；**不是** worker runtime 地址）。来源：`task_business_api_url` 显式配置 > 本机 runtime 回退 `127.0.0.1:{port}` > `server_base_url`（本机 runtime 未显式配置时走回环，远程 runtime 用 `server_base_url`） | 全部 | `event_pipeline.py`（`_enqueue_pipeline_task` / `build_task_env`）/ 对话入队（`routes/chat.py`、`im/handler_async.py`、`im/vod_handler_async.py`、`runtime/scheduler.py`，均经 `resolve_task_server_env`）/ `agent.py` 本机或单地址部署覆盖 |
| `RUNTIME_SERVER_URL` | **worker runtime / A2A 回连基址**（任务 server_url 同语义；`grape` 的 runtime 绑定命令用）。来源：`worker_connect_url`（未配置回退 `server_base_url`） | 全部 | `event_pipeline.py`（`_enqueue_pipeline_task` / `build_task_env`）/ 对话入队（`routes/chat.py`、`im/handler_async.py`、`im/vod_handler_async.py`、`runtime/scheduler.py`，均经 `resolve_task_server_env`）/ `agent.py` 本机或内网 worker 覆盖 |
| `GRAPE_SESSION_TOKEN` | 会话级临时 token（`tk_`，task 生命周期内有效，终态失效） | 全部 | `service.py` `issue_session_token` |
| `GRAPE_CLI_MODE` | CLI 命令过滤模式：`WORKER` = 只显示会话 token（`tk_`）可用的命令（dual + session_only），隐藏 user_only（agent 持 `tk_` 打了也 403） | 全部（注入 session token 的任务） | 随 `GRAPE_SESSION_TOKEN` 注入（`service.py` / `event_pipeline.py`） |
| `TASK_TMPDIR` / `SESSION_DIR` / `TMPDIR` / `TMP` / `TEMP` | **会话级唯一暂存目录**（五键同值，形如 `<worker 临时根>/opencode/{task_id}`，worker 临时根取 `TMPDIR`，缺省 `/tmp`；`TMPDIR`/`TMP`/`TEMP` 与 `TASK_TMPDIR`/`SESSION_DIR` 写同一路径，使默认读标准变量的 `mktemp`/`tempfile`/`git` 等子进程也落到本任务目录，同主机并行任务不再共用 `/tmp` 互相覆写，Issue #6896）。技能写临时 body/req/spec 文件必须用该目录，禁止固定名 `/tmp/opencode/body.md`；`/tmp` **不保证跨 bash 块持久**（沙箱为 tmpfs、每次调用新命名空间、容器重启即丢）。worker 侧按「存在 ≠ 可写 ≠ 持久」探测：缺失/不可写，或跨两次准备被清空、沙箱 tmpfs 时，回退工作区 `<workspace>/.tmp/<task-key>`（0o700，跨命令持久，交付 diff 统一排除 `.tmp/`），再回退 `mktemp -d` 并告警（Issue #2225 / #6017 / #6285 / #6872）；标准 `TMPDIR`/`TMP`/`TEMP` 随各回退档同步指向实际落盘目录，任务结束（含异常、超时）清理时一并移除。**atomcode 例外**：其 headless fs world 只认工位（cwd）为可写根，适配层在 env_extra 合并后把这五键统一改写为 `<workspace>/.tmp`（原值留 `GRAPE_ATOMCODE_TMPDIR_ORIGINAL`），该目录被 `.gitignore` 排除、不进入提交（Issue #6034） | 全部 | `service.py` `enqueue_task` 下发；`agent.py` / `direct_executor.py` / `scheduler.py` 创建校验；`engine/atomcode.py::prepare_env` 收敛 atomcode 临时目录 |
| `GRAPE_TASK_TMPDIR_ORIGINAL` | 平台原下发 `TASK_TMPDIR` 值；仅在实际发生回退时写入，便于诊断「被回退到工作区」的原路径（Issue #6285） | 全部 | worker / direct 执行前 `ensure_session_tmpdir` |
| `GRAPE_SESSION_TMPDIR_FALLBACK` | `0` = 使用平台下发路径；`1` = 已回退（平台变量缺失/不可写、可写但不持久、沙箱 tmpfs、剩余空间不足），日志有告警 | 全部 | worker / direct 执行前 `ensure_session_tmpdir` |
| `GRAPE_SESSION_TMPDIR_MIN_FREE_MB` | 会话暂存目录注入前的**最小剩余空间**（MB，默认 `512`）。候选目录剩余空间低于该值时判定为不可用并回退；非法/非正值回落默认值并告警（Issue #7146） | 全部 | worker / direct 执行前 `_space_probe`（运维可按机型覆盖） |
| `GRAPE_SESSION_TMPDIR_MAX_USED_PCT` | 会话暂存目录注入前的**占用率上限**（百分比，默认 `95`，取值钳制在 `100` 以内）。候选目录占用率达到该值即判定为不可用并回退；非法/非正值回落默认值并告警（Issue #7146） | 全部 | worker / direct 执行前 `_space_probe`（运维可按机型覆盖） |
| `REPO_FULL_NAME` | `owner/repo` 仓库全名（服务端注入，原始语义）。**格式契约（#721）**：形如 `GTDTeam/CodeArts`——**无 host 前缀、无 provider 前缀（`gitcode:`/`github:`）、无 `.git` 后缀**；注入侧统一 `from_repo_key` 归一（幂等），runbook 拼接 clone URL 前仍应做一次归一兜底（见下「runbook clone URL 模板」） | 全部（devops 事件） | `_execute_agent` |
| `REPO_OWNER` | **仓库属主（owner，组织或个人的泛化概念）**；从 repository 拆分，始终不含 `/repo` | 全部（devops 事件） | `_execute_agent`（`split_owner_repo`） |
| `REPO_NAME` | 仓库名（repo，如 `grape`，即 `${REPO_FULL_NAME#*/}`） | 全部（devops 事件） | `_execute_agent`（`split_owner_repo`） |
| `ACCOUNT` | **个人账号（webhook 触发人 / A2A 触发人，如 `Jason7602`）**；与仓库属主解耦，**解析为空时不会回退为仓库属主** | 全部（devops 事件） | `_execute_agent` / `_enqueue_pipeline_task`（`resolve_actor_account`：a2a_event 为 `payload.account` → `actor` → Issue `created_by`） |
| `ISSUE_NUMBER` | Issue 编号（去 # 前缀的数字） | 事件任务（有 Issue） | `_execute_agent` |
| `GRAPE_ISSUE_ID` | **需求卡片 id（issue 表主键，整数**；awaiting-input / pending-review / review-pass 的 `--issue_id` 用此值，**非 ISSUE_NUMBER**） | 事件任务（有 Issue） | `_execute_agent`（按 `(repo_key, issue_number)` 查卡片） |
| `GRAPE_PR_TICKET_ID` | **PR 订阅审核点载体标识**，形如 `pr_<PR号>_<场景id>`（PR 无关联 Issue 时替代 `GRAPE_ISSUE_ID`）。非 CLI 调用可直接作 `pending-review` 的 `--issue_id`；CLI 0.3.4 只收纯数字，改用 `$PR_NUMBER`。**不**注入 `ISSUE_NUMBER`/`GRAPE_ISSUE_ID`（Issue #528 口径） | PR 订阅任务（PR 无关联 Issue） | `event_pipeline._inject_issue_pr_env`（Issue #3593）；hermes ACP env 白名单透传 |
| `PR_NUMBER` | PR 编号 | 事件任务（有真实 PR） | `_execute_agent`（`_inject_issue_pr_env` → `_extract_pr_number`）：`payload.pr_number` → `evt._pr_sub_pr_number` 为显式来源、始终可信；仅 **PR/MR 实体事件**才开放对象结构来源（`payload.pull_request.{number,iid}` / `payload.merge_request.{number,iid}` / `payload.object_attributes.iid`），均为去 `#` 后纯数字，Issue #595。**note_hook_pr**：payload 优先（`noteable_iid` / `merge_request` / `pull_request`），缺失时从结构化 URL（`object_attributes.url` / `merge_request`、`pull_request` 的 `web_url`，形如 .../merge_requests/`<N>`）兜底，不从事件标题猜号，Issue #1579。**Issue #1802 口径**：Issue 实体事件的 `object_attributes.iid` 是 Issue 自身编号，**永不作 PR 号来源**；无真实关联 PR 时**静默不注入** `PR_NUMBER`（不写占位值、不用 `ISSUE_NUMBER` 顶替）；仅 PR/MR 实体解析失败才注入 `PR_NUMBER_PARSE_FAILED=1` 告警。**URL 兜底取到的号会先做一次存在性校验**（`_pr_number_exists`，60s 缓存；明确 404 才丢弃，查询异常按存在处理） |
| `BOT_USERNAME` | 全局 bot 用户名（grape_bot）——**作者过滤/幂等查重必须用它**，缺失时不得退化为「按评论形态判定」 | 全部 devops 事件 + 定时调度（autopilot） | 四条执行路径统一 `_inject_bot_agent_env`（`event_pipeline` ×2 / `direct_executor` / `runtime/scheduler`）；`_resolve_bot_username` 解析为空时**打 warning 而非静默降级** |
| `GRAPE_WORK_BRANCH` | 场景工作基线分支 | Coding/QA/SRE（git 类） | `_read_scene_work_branch` → env_extra |
| `GRAPE_SCENE_ID` | 当前 Issue 绑定的场景标识（issue-219：统一 env 注入；未选定=空串，不回落 default）。**#1745**：跨场景转交后以 Issue 当前归属场景为真值；重派/执行前会按 `issues detail.scene_id` 校正陈旧快照（PR 订阅任务保留订阅场景）。未绑定场景时本机执行与远端 worker **同源回退仓库默认场景 `dev_scene`**（不再一边给 dev_scene、一边清空）。**#6007**：注入前按**当前场景注册表**（repo/全局场景行 → market 官方模板 → pipelines.json）实时判定有效性——场景重建后的旧 id（注册表已不存在）不再注入：能按同名映射到重建后的新 id 时注入新 id，否则回退 `dev_scene`/按「未绑定」处理；注册表查询异常保守沿用原值 | 全部（devops 事件，含注入场景的任务） | `_inject_scene_env` → `resolve_scene_id`（`scene_registration_status`/`resolve_scene_replacement`）；执行前 `reconcile_task_scene_env` |
| `GRAPE_SCENE_SCOPE_ON_ERROR` | 场景技能 scope 判定降级开关（服务端读，非注入给 agent）：`deny`（默认）= 查询异常 fail-closed；`allow` = 查询异常按放行并标 source=db_error，仅在 DB 抖动阻断派发时临时打开 | 平台进程 | `scene_skill_scope._env_error_policy` |
| 场景自定义变量（`custom_fields`） | 场景高级选项配置的自定义环境变量，**以变量名直接注入**（如 `MY_API_KEY`、`HUAWEI_AK`），技能 `os.environ.get('VAR_NAME')` 直接读取；支持 `is_secret`（页面掩码）与 `scope`（按 agent 过滤，默认 all） | 配置了 custom_fields 的场景（按 scope 匹配的 agent） | `_inject_scene_env` → env_extra |
| `BOT_GITCODE_TOKEN` | 仓库 bot token（仓库身份，事件任务） | **非 chat**（devops 事件） | `_assemble_env`（互斥） |
| `BOT_GITHUB_TOKEN` | GitHub 仓库 bot token | 非 chat（GitHub 仓库） | `_assemble_env`（互斥） |
| `USER_GITCODE_TOKEN` | 当前用户 GitCode token（用户身份） | **Chat 专用** | `_assemble_env`（互斥） |
| `USER_GITHUB_TOKEN` | 当前用户 GitHub token | Chat（GitHub 关联） | `_assemble_env`（互斥） |
| `DEVOPS_SKILLS_DIR` | 技能目录 | 全部 | 各引擎 get_env |
| `DEVOPS_EVENT_TYPE` | **触发事件类型**（`issue_opened` / `issue_comment` / `a2a_event` / `push` / `pr_merge` / `vod_signal` 等）——「在响应什么事件」 | 全部 | 正常入队由 `_enqueue_pipeline_task` 落任务行 event_type，执行侧以任务行覆写该变量；直连 / 复派发 / 失败快照 / 对话入队由 `build_task_env(event_type=)` 写入。缺失时技能走 `issues detail` events 反推（见下「DEVOPS_EVENT_TYPE 缺失降级」） |
| `AGENT_NAME` | **Agent 角色显示名**（`Issue Agent` / `QA Agent` / `Coding Agent` / `VOD Agent`…）——「我是谁」，skill 评论前缀 `[$AGENT_NAME]` 用；**它不是账号，禁止当评论作者过滤依据**（作者过滤用 `BOT_USERNAME`） | 全部 | `_inject_bot_agent_env` → `get_agent_display_name(agent_type)` |
| `GIT_ASKPASS` | git 凭据辅助脚本（BOT_GITCODE_TOKEN） | Coding/QA/SRE（git workflow） | `repogit.askpass_path` |
| `MAVEN_OPTS` / `MAVEN_USER_HOME` | Maven 本地仓库与 wrapper home 指向**会话工作区** `<cwd>/.m2`（`-Dmaven.repo.local=<cwd>/.m2/repository`），可写且跨命令复用；从种子缓存预热常用依赖（如 h2）。**Issue #5176**：消除 `/root/.m2` 只读导致的 `Read-only file system` / `h2 not cached` | Coding（Maven 项目） | `workspace_cache_env.maybe_inject_maven_env` → env_extra |
| `GRAPE_MAVEN_REPO_LOCAL` / `GRAPE_MAVEN_REPO_READONLY` | 上述 Maven 本地仓库落点；`true` = 工作区不可写，前置检查 fail-closed 并给降级指引 | Coding（Maven 项目） | `workspace_cache_env.inject_maven_workspace_env` |
| `GRAPE_MAVEN_SEED_HOME` / `GRAPE_MAVEN_SEED_DEPS` | 依赖预热种子缓存（默认 `~/.m2`）与依赖清单（默认 `com/h2database/h2,wrapper`，逗号分隔） | Coding（Maven 项目） | `workspace_cache_env.preseed_maven_repo` |
| `PNPM_HOME` / `npm_config_store_dir` / `pnpm_config_store_dir` | pnpm 存储根与 store 指向会话暂存目录 `<TASK_TMPDIR>/pnpm-home` 与 `<TASK_TMPDIR>/pnpm-store`；store 两套前缀同写同值（pnpm 11 认 `pnpm_config_store_dir`）；**未显式指定时**逐个补齐，显式 `env_extra` 值一律保留。**Issue #7600**：`/root/.local/share/pnpm` 只读导致 `pnpm -r typecheck/test` 报 `ENOENT mkdir .../pnpm/store` | Coding/QA（Node 项目） | `executor._apply_pnpm_store_env_contract` → `workspace_cache_env.inject_pnpm_store_env` |
| `GRAPE_PNPM_STORE_PATH` / `GRAPE_PNPM_STORE_READONLY` / `GRAPE_PNPM_STORE_READONLY_REASON` | 启动探活解析出的 pnpm store 路径；`true` = 不可写，装配阶段输出结构化告警 + `--config.store-dir=<可写路径>` 降级提示，**fail-open 不阻断** | Coding/QA（Node 项目） | `workspace_cache_env.probe_pnpm_store` |
| `GRAPE_GITDIR_IN_WORKSPACE` | 是否把 worktree gitdir 主动迁入会话工作区 `<cwd>/.git-session`（sandbox `workspace-write` 只放行 cwd 时免逐次提权）；`1`/`0` 显式优先，未设时跟随 `GRAPE_AGENT_SANDBOX`。**Issue #5176** | Coding/SRE（git 类） | `repogit._gitdir_workspace_local_enabled` |
| `PUPPETEER_CACHE_DIR` / `PLAYWRIGHT_BROWSERS_PATH` | 浏览器缓存根按主机架构分目录（`<cwd>/.native-cache/<arch>/puppeteer`、`<cwd>/.native-cache/<arch>/playwright`）；架构进入缓存身份，异架构存量缓存不会跨任务复用。**Issue #7358** | Coding/SRE | `workspace_cache_env.maybe_inject_native_cache_env` |
| `GRAPE_NATIVE_BINARY_TARGETS` | 额外定点校验的原生二进制文件/目录（`os.pathsep` 或逗号分隔，相对路径按工作区解析）；默认扫描浏览器缓存根与 node_modules 下的已知浏览器产物 | Coding/SRE | `dependency_check` 读取任务 env |
| `GRAPE_NATIVE_ARCH_CHECK_HOME` | `1` = 工作区预检同时校验 `~/.cache/puppeteer`、`~/.cache/ms-playwright`；默认只校验工作区。默认关闭避免与任务无关的全局缓存阻断校验 | 平台进程 / 任务 env | `dependency_check._native_arch_missing` |
| `GRAPE_SKIP_PRERENDER` / `GRAPE_DEGRADED_PRERENDER` / `GRAPE_PRERENDER_SKIP_REASON` / `GRAPE_PRERENDER_SKIP_STEPS` | 跳过前端预渲染的显式降级开关（默认关闭）；开启时任务 env 与提示词给出跳过指令及降级原因、受影响步骤，结果上报由 `agent._do_report` / `direct_executor` 强制前缀标注并在结果摘要保留。**Issue #7358** | Coding | `prerender_skip.apply_skip_prerender` |

`GRAPE_NATIVE_BINARY_TARGETS` / `GRAPE_NATIVE_ARCH_CHECK_HOME` 与 `declared_anomalies`
是预检的可观测面：默认只定点扫描浏览器缓存根与 `node_modules` 下的已知产物，额外目标与
home 缓存需显式开启，避免把与任务无关的全局缓存纳入阻断。预检只在二进制实际 ELF 架构
与本机不符时 fail-closed；目录名声称的架构与实际不符但文件本机可执行时只记
`declared_anomalies` 告警，因为此时能跑的是目录标签写错，按失配阻断会误伤可运行构建。

> 注：`HUAWEICLOUD_SDK_AK/SK`、`CODEARTS_CLI_AK/SK`、`GITHUB_PUBLISH_REPO`、`GITCODE_PUBLISH_REPO`、
> `CLAWHUB_OWNER_HANDLE` **已不再经环境变量注入**（#219 按需获取）——技能需要时通过自定义场景变量（场景高级选项 custom_fields，变量名直接注入）
> 或按需 API 获取。

> **`ACCOUNT` 取值优先级（Issue #1668）**：
> 1. `a2a_event`：`payload.account`（A2A 交办方显式携带的触发人）→ 事件 `actor`；
>    - `/api/a2a` 入口的事件 `actor` 取**已认证调用方登录名**（JWT / API Key 可提供；会话 token 无登录名时为空）；
>    - 内部派生的 a2a_event（订阅 / PR 订阅 / VOD 重派）继承来源事件的 `actor`；
> 2. 其余事件：事件 `actor`（webhook 触发人）→ `payload.account`；
> 3. 仅 `a2a_event`：上述为空时按 `issue_number` 查 `issue.created_by`（Issue 创建人）；
> 4. 仍为空 → 注入空串，并在服务端事件日志输出结构化告警 `ACCOUNT_MISSING`（含 `event_type` / `issue_number` / `repository` / 实际回退链 `fallback`）。
>
> **禁止回退为仓库属主（`REPO_OWNER`）**——个人账号与仓库属主解耦；A2A payload 的 `account` 与事件记录 `actor` 同步使用该解析结果。
> 订阅 / PR 订阅 / VOD 重派等派生的 a2a_event 会把解析结果同时写入事件 `actor` 与落库 `payload.account`，保证下游任务与事件查询一致。
> `issue_opened` / PR 等非 A2A 事件的 `ACCOUNT` 仍取 webhook 触发人 `actor`，行为不变。

> **`AGENT_NAME` 与 `DEVOPS_EVENT_TYPE` 的区别**：两者是正交的两个维度——
> `AGENT_NAME` = **身份**（谁在执行，按 agent_type 的角色显示名，如 `QA Agent`，用于 `[$AGENT_NAME]` 评论前缀）；
> `DEVOPS_EVENT_TYPE` = **时机**（在响应什么触发事件，如 `issue_comment`/`push`，技能据此分派分支）。
> 例：同一 `QA Agent`（名字恒为 `QA Agent`）可以在 `pr_opened`、`issue_comment` 等不同事件类型下被触发。

### DEVOPS_EVENT_TYPE 缺失降级（Issue #6190）

服务端以任务行 event_type 为主口径：正常入队由 `_enqueue_pipeline_task` 落任务行
event_type，执行侧以任务行覆写 `DEVOPS_EVENT_TYPE`；直连、复派发、失败快照与对话入队
由 `build_task_env(event_type=)` 写入。技能无需额外反查。仍遇到变量为空
（旧任务快照 / 事件行 event_type 缺失 / 手工重放）时，技能入口按当前 Issue 的最近事件反推：

```bash
EVENT_TYPE="${DEVOPS_EVENT_TYPE:-}"
if [ -z "$EVENT_TYPE" ]; then
  EVENT_TYPE="$(grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" \
    --number "$ISSUE_NUMBER" --json-out | jq -r '.latest_event.event_type // empty')"
fi
```

边界：
- 反推只认 `issues detail.latest_event.event_type`（或 `grape git-repo issues comments list` 之外的事件接口），不按评论内容猜类型；
- `a2a_event` 复派发本身就是一次 A2A 事件，反推结果应为 `a2a_event`；反推为空说明事件链不可查，按「入口类型未知」显式记录，不默认成 `issue_opened`；
- 反推结果是降级路径，变量存在时一律以注入值为准。

## 会话级暂存目录（Issue #2225 / #6017 / #6285 / #6896）

共享 worker 上并发 Agent 会话共用固定名暂存文件会互相覆写，可能把其他 Issue 的正文写进线上 Issue/PR。
平台为每个任务下发唯一暂存目录，技能应统一使用：

```bash
TMP="${TASK_TMPDIR:-${SESSION_DIR:-$(mktemp -d)}}"
printf '%s' "$BODY" > "$TMP/body.md"
```

- 标准 `TMPDIR`/`TMP`/`TEMP` 与 `TASK_TMPDIR`/`SESSION_DIR` 指向同一任务目录，随回退档同步、随任务结束
  移除；这样子进程里读标准变量的 `mktemp`/`tempfile`/`git` 也受任务隔离（Issue #6896）。atomcode 适配层
  把五键统一改写为 `<workspace>/.tmp`（见上表）。

- 平台只下发路径，worker/direct **在建树与 cwd rebind 之后**创建并做可写探针；目录名由 task_id 派生。
- **`/tmp` 不是持久目录**：沙箱把 `/tmp` 挂成私有 tmpfs，容器/沙箱重置即清空。`TASK_TMPDIR`
  的存在与可写不能证明跨 bash 块持久（Issue #6285）。
- **长时命令日志落 `$GRAPE_TASK_LOG_DIR`**（Issue #7580）：全量门禁等长时命令的后台日志
  写会话工作区 `<workspace>/.tmp/<task-key>/logs`，不用 `/tmp`；该目录随任务生命周期持久，
  每次 bash 调用读到同一路径，任务结束（含失败/取消）随工作区暂存目录统一回收，不残留。
  sweeper 对仍在写入（`ttl` 内有子项更新）的任务 /tmp 不做执行期回收，待任务结束后按 TTL
  统一清理（`SWEEPER_TASK_TMPDIR_TTL_SECONDS`，`SWEEPER_TMP_TTL_SECONDS`）。
- 持久性探针：声明的 `/tmp` 路径首次准备时写入标记，**期望令牌持久化到工作区**
  `<workspace>/.tmp/<task-key>/.grape-session-persist-expect`；下次准备（含跨进程重启/单次
  prepare）比对标记，标记丢失（两次 bash 块之间被清空）判为非持久。`GRAPE_AGENT_SANDBOX`
  开启时 `/tmp` 为 tmpfs，直接按非持久处理。探针失败 fail-open 回旧行为并 WARN——不因探测本身阻断任务。
- **每次任务准备 + 执行前校验**：`ensure_session_tmpdir` 首次准备写探针与期望令牌并信任声明路径；
  `verify_session_tmpdir` 供执行器在真正执行前复核（比对工作区期望令牌与声明目录探针），
  清空则立即回退工作区。会话结束 `cleanup_session_tmpdir` 必须与声明路径一并清理工作区期望目录。
- **跨调用事实源**：任务环境文件（`.grape-task-*.env`）除敏感变量外，落 `TASK_TMPDIR` /
  `SESSION_DIR` / `GRAPE_SESSION_TMPDIR_SCOPE` / `GRAPE_SESSION_TMPDIR_FALLBACK`，值与当次真实
  目录一致；shell 工具调用经 `BASH_ENV` 读到同一份决策（Issue #6872）。
- **每次 shell 调用前复校验**：任务环境文件尾段在每次 `BASH_ENV` source 时重比持久探针令牌并用
  `stat -f` 判文件系统类型；声明目录消失或落在 tmpfs（私有命名空间、每次调用新挂载）即切到工作区
  `<workspace>/.tmp/<task-key>` 并回写状态，向 stderr 输出结构化告警（`task_id` + 原路径 + 新路径 +
  原因 `sandbox-tmpfs` / `cleared-between-calls`）。该判定不依赖 `GRAPE_AGENT_SANDBOX` 单一开关。
- **交付通道（Issue #7320）**：guard 不再只挂 dsh 的 file-channel——所有引擎都在执行入口生成任务
  环境文件并下发；引擎自带 `BASH_ENV` 时串联（先 source 原文件再落事实项与复校验尾段），不覆盖原语义。
  `sh`/`dash`/`zsh`/`ksh` 不读 `BASH_ENV`，由任务持久目录下的同名 PATH 垫片在每次工具调用前 source
  同一份复校验尾段，因此复校验不依赖具体 shell 的初始化解法。
- **事件三分类（Issue #7320）**：失效/切换写 WARNING 结构化事件，`class` 为 `declared_reclaimed`
  （声明目录被回收）/ `tmpfs_nonpersistent`（tmpfs 不可持久）/ `fallback_failed`（回退不可建/不可写，
  含显式失败 `SessionTmpdirFallbackError`）；字段含 `component=worker`、`task_id`、`task_key`、原路径、
  新路径、`engine`、`worker_version`，可按 `task_id` 或 `session tmpdir` 检索并归属构建。
- **锚点缺失探针兜底（Issue #7492）**：持久探针令牌缺失不等于会话只读。准备/校验与复校验尾段
  先在工作区持久目录 `<workspace>/.tmp/<task-key>` 写探针，写入成功即按可写继续（事件
  `anchor recovered`，`class=declared_reclaimed`）；写入失败才回落只读，事件
  `anchor missing` 带 `reason=anchor-missing-probe-failed`、`class=fallback_failed`、`readonly=true`，
  可按 `task_id` 检索。
- **复校验边界（Issue #7320）**：复校验挂在 shell 启动——`bash` 经 `BASH_ENV`、`sh`/`dash`/`zsh`/`ksh`
  经 PATH 垫片。不经过 shell 的工具调用、以绝对路径 `/bin/sh` 直调、或 shebang 不经 PATH 解析的执行
  （如 `env -i sh`、`#!/bin/bash` 脚本自身）不触发 `BASH_ENV`/垫片，声明根在其内部消失时仍以原路径运行；
  锚点读写应优先走 `bash`/PATH 解析的 shell，并自行校验 `$TASK_TMPDIR` 存在。
- 平台变量已注入但路径不可写（只读 `/tmp` 等）或**可写但不持久** → 回退工作区
  `<workspace>/.tmp/<task-key>`：0o700、随 worktree 生命周期持久、跨 bash 调用同路径；
  交付判定统一按 `.tmp/` 排除，不会把临时产物当成交付证据。原下发值写入
  `GRAPE_TASK_TMPDIR_ORIGINAL`。再失败才回退 `mktemp -d`
  （`GRAPE_SESSION_TMPDIR_FALLBACK=1`），不静默退回固定名。
- **注入前剩余空间预检（Issue #7146）**：可写只证明能写少量字节，`/tmp`（tmpfs）近满时写探针仍
  通过、链路中途才 ENOSPC。`ensure_session_tmpdir` 对每个候选目录按 `GRAPE_SESSION_TMPDIR_MIN_FREE_MB`
  与 `GRAPE_SESSION_TMPDIR_MAX_USED_PCT` 判定剩余空间/占用率，不足即继续回退；`verify_session_tmpdir`
  切换工作区前同样复检。原因码：`low-free`（剩余低于下限）、`high-used`（占用率达上限）、
  `space-stat-failed`（`disk_usage` 异常）、`low-space`（声明目录空间预检失败）。候选目录全部不可用
  时抛 `SessionTmpdirFallbackError`，worker / direct / autopilot 执行路径均在任务启动前阻断
  （不再以不可用路径带病运行）；回退/高占用/阻断累计量分别经 `grape_session_tmpdir_space_fallback_total` /
  `grape_session_tmpdir_high_usage_total` / `grape_session_tmpdir_unavailable_total` 暴露到 `/metrics`，
  远端 worker 同值随心跳落库并由控制面按 host 转成 `grape_node_session_tmpdir_*` 序列。
- `/tmp` 可持久的既有环境（如未开沙箱的本机 worker）不触发回退、不打 WARN，行为不变。
- 会话结束由执行器清理自身子目录（工作区回退只删本会话子目录，不删共享 `.tmp` 根）；
  sweeper 另按 TTL 仅兜底清理 `/tmp/opencode` 存量平铺文件与超时会话子目录
  （`SWEEPER_TASK_TMPDIR_TTL_SECONDS`，默认 7200 秒），不清理工作区 `.tmp`。
- **技能锚点文件**统一写 `$TASK_TMPDIR`；读取时若锚点缺失，先输出「环境不持久」诊断并
  复核 `$GRAPE_TASK_TMPDIR_ORIGINAL` / `$GRAPE_SESSION_TMPDIR_FALLBACK`，**不得直接判定只读
  （ro）**而把可写会话降级为只读交付。

## 发布前 Issue 号一致性断言（Issue #2225）

`grape git-repo issues update`（正文写入）、`grape git-repo pulls create` / `pulls update`
在落上游前校验正文主语 `Issue #N`、PR 标题首个 `#N`、`related_issue_nums` 与当前会话任务 Issue
是否一致；不一致返回 409 且不产生线上写入。该断言无放行参数，仅会话 token 启用；用户 JWT / API Key（非会话 token）不启用该断言。

> **`GRAPE_SERVER_URL` 注入守护（Issue #3766）**：注入前按候选链（`task_business_api_url` → 本机业务端口 → `server_base_url`）探测业务 API，依次尝试 `/api/health`（要求 `server=ok`）、`/openapi.json`（含 `/api/issues`、`/api/git-repo` 路由）、`/api/issues/mine`（2xx JSON 或 401/403 鉴权挑战）。命中 301/302/404 等 admin 前端接管签名时判为不可用并回退到下一个可用候选；全部不可用时默认 `warn`（保留运维声明值并 `error` 告警），`GRAPE_BUSINESS_API_GUARD=strict` 可阻断注入，`=off` 保留 Issue #1731 旧行为。`task_business_api_url` 必须指向业务 API，不能填 admin 前端域名。

## GitCode Token 互斥注入（关键）

`_assemble_env`（`agent/executor.py`）按执行类型**互斥注入** token：

```
Chat 任务  → 只注入 USER_GITCODE_TOKEN（用户身份；不用 bot token 冒充用户）
事件任务  → 只注入 BOT_GITCODE_TOKEN（仓库身份；不注入用户 token）
```

- 二者**不同时注入**（防用户对话上下文暴露仓库 bot token）。
- GitHub 仓库额外注入 `BOT_GITHUB_TOKEN` / `USER_GITHUB_TOKEN`。
- 自定义 provider 凭据（openai 等，按 `get_credentials`）与 GITCODE token 无关，chat 与 devops **都按 user_id 注入**。

## 按 Agent 类型的可用性

| Agent | 仓库身份 token | 用户身份 token | 场景字段 |
|-------|----------------|----------------|----------|
| VOD | BOT_GITCODE_TOKEN | — | ✓ |
| Issue | BOT_GITCODE_TOKEN | — | ✓ |
| Coding | BOT_GITCODE_TOKEN | — | ✓（工作分支） |
| QA | BOT_GITCODE_TOKEN | — | ✓ |
| SRE | BOT_GITCODE_TOKEN | — | ✓ |
| Chat | — | USER_GITCODE_TOKEN | — |

> Chat 用当前登录用户身份；事件任务用仓库 bot 身份。
> 华为云/CodeArts AK-SK 与发布目标（gitcode/github publish repo、ClawHub handle）**不再 env 注入**（#219），
> 技能需要时走**自定义场景变量**（场景高级选项 custom_fields，变量名直接注入）或按需 API。

## Skill 开发建议

1. **读 GitCode 仓库信息**：
   ```bash
   echo "repo=$REPO_FULL_NAME issue=$ISSUE_NUMBER"
   curl -sH "Authorization: Bearer $BOT_GITCODE_TOKEN" \
     "https://api.gitcode.com/api/v5/repos/$REPO_FULL_NAME"
   ```
2. **调 Grape 内部 API**：用 `GRAPE_SERVER_URL` + `GRAPE_SESSION_TOKEN`（鉴权 Bearer）。
3. **CLI 命令范围**：环境已注入 `GRAPE_CLI_MODE=WORKER`——`grape --help` / `grape commands` 只会列出
   **会话 token（`tk_`）可用的命令**（dual + session_only，含 git-repo / issues 读 / a2a / tasks 等）；
   user_only（skills 管理 / settings / repos 平台管理 等）已被过滤——agent 不要尝试调用它们（服务端仍会 403）。
4. **华为云/CodeArts 凭据**：不再经 env 注入——需要云能力的 SRE/skill 通过**自定义场景变量**（场景高级选项
   `custom_fields`，变量名直接注入）读取，或在技能 SKILL.md 中声明按需获取方式。
5. **场景读取**：`printenv GRAPE_SCENE_ID` 确认当前 Issue 绑定的场景（空串=尚未判定）；
   自定义字段以**变量名直接注入**——`printenv <NAME>` / `os.environ.get('<NAME>')` 直接读值。
   **跨场景转交/重入时以 `issues detail` 返回的 `scene_id` 为权威**，`GRAPE_SCENE_ID` 作兜底：
   两者不一致时按真实值执行 `scenes detail --scene_id <真实值>` 重取节点后重试，
   仅当真实场景确实不含目标节点时才进入待确认（Issue #1745）。
   **scenes detail 404 降级（#6007）**：返回 `error_code=scene_not_found` 时，读取响应
   `candidates`（同名/同 scope 候选）或改用 `grape scenes list --repo <owner/repo> --json-out`
   反查当前注册表场景，以候选 id 重新校验后再继续；不要用裸 404 直接判定「流程无 QA 节点」。
6. **git 操作**：用 `GRAPE_WORK_BRANCH` 作工作基线；`GIT_ASKPASS` 已注入 `$BOT_GITCODE_TOKEN`。
7. **token 安全**：`BOT_GITCODE_TOKEN`/`USER_GITCODE_TOKEN` 是敏感变量——**不要 printenv 打印/写入日志**；
   平台已有脱敏（[REDACTED]）。token 仅在进程内有效、删除即失效（GRAPE_SESSION_TOKEN 生命周期=任务）。

### 五.1 runbook clone URL 模板（规范写法，#721）

runbook 需要本地 clone 仓库时，**先归一再拼接**，禁止把 `$REPO_FULL_NAME` 直通进 URL
（直通在注入值带 provider 前缀/为空时会拼出错误地址，见用户反馈 488 / Issue #721）：

```bash
# 1) 归一 + 校验（owner/repo 两段、无前缀、无 .git）
REPO_URL_PATH="$(printf '%s' "${REPO_FULL_NAME:-}" | sed 's#^[a-z]*:##; s#\.git$##')"
case "$REPO_URL_PATH" in */*) : ;; *) echo "REPO_FULL_NAME 非法（应为 owner/repo）: ${REPO_URL_PATH:-<空>}" >&2; exit 1 ;; esac

# 2) 拼接（host 按仓库 provider 选择；gitcode 仓库固定如下）
CLONE_URL="https://gitcode.com/${REPO_URL_PATH}.git"

# 3) clone（不要 2>/dev/null 吞错；也不要 clone 失败后盲目 || git pull 掩盖根因）
grape git clone "$CLONE_URL" "$repo_dir" || { echo "clone 失败: $CLONE_URL" >&2; exit 1; }
```

### 五.2 clone 失败排查指引（#721）

**第一步：校验变量值**（只回显非敏感仓库变量）：

```bash
echo "REPO_FULL_NAME=[${REPO_FULL_NAME:-}] REPO_OWNER=[${REPO_OWNER:-}] REPO_NAME=[${REPO_NAME:-}]"
test -n "$REPO_FULL_NAME" && test -n "$REPO_OWNER" && test -n "$REPO_NAME" || echo "存在空值：漏注入（同族 #584 BOT_USERNAME / #595 PR_NUMBER），如实报错勿猜"
```

**常见错误模式对照**：

| 症状 | 典型错误 URL | 根因 | 处理 |
|------|--------------|------|------|
| clone 404 / repository not found | `https://gitcode.com/gitcode:owner/repo.git` | `$REPO_FULL_NAME` 带 provider 前缀直通拼接 | 按五.1 归一后再拼；上报注入侧异常 |
| clone 404 / repository not found | `https://gitcode.com/.git` | `$REPO_FULL_NAME` 为空（漏注入） | 排查任务 env_extra；勿猜仓库名 |
| 404 / repository not found | `https://gitcode.com/owner/repo`（缺 `.git`） | 模板漏 `.git` 后缀 | 模板补 `.git`（部分 provider 必需） |
| Could not resolve host | `https://gitcode.com/owner/repo.git` 用于 GitHub 仓库 | host 与 provider 不匹配 | GitHub 仓用 `https://github.com/owner/repo.git` |
| Authentication failed | URL 正确 | 凭据/权限（401 token 失效；403 需维护者权限） | 401 说明凭据失效；403 需管理员配置，不换 token |
| 拼接正确仍 clone 失败 | — | 网络/远端临时故障 | 重试 1 次，仍失败如实报错（附手工命令） |

**同族一致性核对结论（#584/#595/#721）**：三者的根因形态一致——「runbook 依赖的环境变量与实际注入值/格式不匹配」。
`BOT_USERNAME`（#584，`_resolve_bot_username`）、`PR_NUMBER`（#595，`_inject_issue_pr_env`）、
`REPO_FULL_NAME`（#721，`from_repo_key` 归一）均已纳入注入侧统一口径与保留名清单
（`src/scene_custom_env.py` `_RESERVED_ENV_NAMES`，场景自定义变量不可覆盖）；
测试见 `tests/runtime/test_issue_573_bot_agent_env_injection.py`、`tests/runtime/test_issue_528_pr_sub_env_injection.py`、
`tests/runtime/test_issue_721_repo_full_name_env.py`。

### 五.3 技能如何使用自定义场景变量

场景高级选项 `custom_fields`（`[{name, value, is_secret?, scope?}, ...]`）**以变量名直接注入**——`name` 即环境变量名，技能直接读取，无序号/映射。

```bash
# 直接读取（printenv / os.environ.get）
printenv HUAWEI_AK
# 或
python3 -c 'import os; print(os.environ.get("HUAWEI_AK",""))'
```

对齐场景（例：把原 `HUAWEICLOUD_SDK_AK/SK` 改为场景自定义字段）：
```json
{"custom_fields": [
  {"name": "HUAWEI_AK", "value": "LTAxxx"},
  {"name": "HUAWEI_SK", "value": "xxxyyy", "is_secret": true},
  {"name": "DEPLOY_ENV", "value": "prod", "scope": ["all"]}
]}
```

注意：值只进 env、不进 prompt；技能 PRINTENV 时**不要回显敏感值到日志/评论**。

## 关键代码位置

| 环节 | 位置 |
|------|------|
| env_extra 组装 | `src/api/event_pipeline.py` `_execute_agent`（~L1653 起） |
| 场景字段注入 | `_inject_scene_env`（`src/api/event_pipeline.py`） |
| 会话级 token | `src/api/auth_token.py` `issue_session_token`（TTL 6h） |
| token 互斥注入 | `src/agent/executor.py` `_assemble_env`（L212-254） |
| env 落库 | `src/runtime/service.py` `enqueue_task` env_extra（L574-591） |
| Worker 侧加载 | `src/runtime/agent.py` `_execute_task`（~L950） |
| 引擎 get_env | `src/runtime/opencode.py` / `codearts.py` / `hermes.py` / `codex.py` |