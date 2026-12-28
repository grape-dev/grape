# 环境变量与参数（qa-cli）

> version_source：以 `$GRAPE_WORK_BRANCH` 为开发基线；SKILL.md「环境变量」节只保留派生代码块，本文件承载变量语义与用途表。

| 变量 | 语义 | 用途 |
|------|------|------|
| `GRAPE_SERVER_URL` | 服务端基址（`grape` 自动读取，`--base-url` 可覆盖） | **QA 任务环境实测可能指向不可达 runtime 主机（connect timeout 约 30s）**——不要盲传 `--base-url "$GRAPE_SERVER_URL"`；先按「服务端基址可达性」探测，再决定是否回退 |
| `GRAPE_BASE_URL` | 公共网关基址（优先级高于 `GRAPE_SERVER_URL`） | 公共网关通常**不接受会话级 `tk_` token**（401/403）——`tk_` 会话下勿用；遇 401/403 属凭据域不符，不是地址问题 |
| `GRAPE_ISSUE_BASE_URL` | issues / 评论域 runtime 基址（平台注入） | issues、comments、feedback 类命令超时/不可达时作 `--base-url` **一次性**候选 |
| `GRAPE_VCS_BASE_URL` | git-repo / VCS 域 runtime 基址（平台注入） | `git-repo`（pulls/commits/contents/checks 等）类命令超时/不可达时作 `--base-url` 一次性候选 |
| `GRAPE_A2A_BASE_URL` | A2A 域 runtime 基址（平台注入） | A2A 交办类命令超时/不可达时作 `--base-url` 一次性候选 |
| `GRAPE_BASE_URL_SOURCES` | 平台注入的基址来源 JSON（域 → 来源，如 `business=unreachable_fallback`） | 只用于判读「本域基址是否为回退值」；属环境读数，不得写入日志/评论/文件 |
| `GRAPE_AUTH_READY` | 平台发布的凭据就绪位（`1` 表示已就位；**只判 `=1`**，`0`/空都不算） | 三态门禁之一；不打印值以外的任何凭据信息 |
| `GRAPE_AUTH_FILE` | 本任务 0600 临时凭据文件路径（dsh/aishell 等 scrub 引擎下 token 被洗，凭据只经此文件到达） | 三态门禁之一（`-r` 且 `-s`）；`grape` CLI ≥0.3.4 自动读取，禁止 `cat`/打印/拼进 argv |
| `GRAPE_SESSION_TOKEN` | 会话级临时 token（`tk_`，任务生命周期有效） | `grape` 自动认证；终态后失效 |
| `REPO_FULL_NAME` | `owner/repo` 仓库全名，**仓库标识的唯一权威** | A2A 交办 `repository` / 场景查询 / 派生 `REPO_OWNER`+`REPO_NAME` |
| `REPO_OWNER` | **仓库属主（owner，组织或个人泛化，不含 `/repo`）**；服务端注入**可能为空或不是仓库属主**，缺失或与 `REPO_FULL_NAME` 不自洽时按 `${REPO_FULL_NAME%/*}` 派生覆盖并告警 | `grape ... --owner "$REPO_OWNER"` |
| `REPO_NAME` | 仓库名；服务端注入**可能为空**，缺失或与 `REPO_FULL_NAME` 不自洽时按 `${REPO_FULL_NAME#*/}` 派生覆盖并告警 | `grape ... --repo "$REPO_NAME"` |
| `ACCOUNT` | **个人账号（webhook 触发人 `actor`，与仓库属主解耦，可能是机器人账号）** | **仅作 actor 用途**：A2A payload `account` 字段、评论署名说明；**禁止用作 `--owner`**（它是「谁触发了事件」，不是「仓库属主」，误用会打到错误仓库） |
| `ISSUE_NUMBER` | Issue 编号（数字，无 # 前缀） | A2A `issue_number` |
| `GRAPE_ISSUE_ID` | 需求卡片内部 id（issue 表主键，int） | `pending-review`/`review-pass`/`review-reject` 的 `--issue_id` 用此值（非 ISSUE_NUMBER）；未注入时降级用 `issues detail` 解析 |
| `PR_NUMBER` | PR 编号 | `--number "$PR_NUMBER"`；评论/`review_points` 引用；**A2A `pr_number` 固定 `0`**（PR 编号只写 `context`） |
| `GRAPE_SCENE_ID` | 当前 Issue 绑定的场景 ID（未选定=空串） | `grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER"` 取场景节点，判断 A2A 目标 |
| `GRAPE_WORK_BRANCH` | 目标合入分支（PR 的 base；缺省取仓库默认分支，如 main/master） | 变更检视/工作流审查判断基准；`qa-runbook-analysis.md` Step A1 解析为 `$WORK_BRANCH` |
| `AGENT_NAME` / `BOT_USERNAME` | `AGENT_NAME`=Agent 显示名；`BOT_USERNAME`=Bot 在 VCS 平台的用户名（缺省时仅按 `bot` 后缀判据） | 评论 body 前缀 `[$AGENT_NAME]`（构造 `--json` 时用双引号展开）；`issue_comment` 入口的评论作者判定 |
| `DEVOPS_EVENT_TYPE` | 事件类型（如 `pull_request_opened`） | 判断入口/是否执行配置检查 |
| `GRAPE_LINKED_REPOS` | 关联仓库列表 JSON（场景高级选项配置） | 关联仓库联合审查（见 `linked-repos-joint-review.md`） | 场景配置了关联仓库时 |
| `GRAPE_LINKED_WORKTREES` | 关联仓库 worktree 路径列表 JSON（平台自动初始化） | 读取关联仓库代码 | qa 任务且有 linked_repos 时 |

## `ACCOUNT` 不是 owner

它只是 webhook 触发人 `actor`（可能是机器人账号），**禁止**用于 `--owner`/`--repo`。只要 `REPO_FULL_NAME` 正确，先用 SKILL.md「环境变量」节片段派生 `REPO_OWNER`/`REPO_NAME`，再执行 `git-repo`/`issues` 命令。

## `GRAPE_WORK_BRANCH` 语义（重要，避免误判）

它是**整个仓库/场景的开发基线分支**，可能是长期分支（`dev`/`weekly-xx`）**或 `feat/issue-N`（N 不一定等于当前 Issue/PR 编号，是场景配置的基线名）**——不是"当前 Issue 的专属分支"。

- **默认采用服务端注入值作为 PR 审查的基准确认**；未注入时以 PR 的 `base.ref`（>= 仓库默认分支）为 `$WORK_BRANCH`。
- 即使它叫别的 Issue 分支名，也不要因名字含其它 Issue 号就丢弃/改写为 main；仅当 PR `base.ref` 明确指向其它分支（stacked PR 依赖）时以 PR base 为准。
- 优先级：`GRAPE_WORK_BRANCH`（权威）> PR `base.ref` > 仓库默认分支 > `main` 探测。

## 服务端基址可达性（QA 任务环境必检）

> 背景：QA 任务注入的 `$GRAPE_SERVER_URL` 可能指向不可达的 runtime 主机（实测 connect timeout 约 30s），实际可达基址由同域 per-domain 变量注入；`$GRAPE_BASE_URL` 可能是公共网关（拒绝 `tk_` 会话 token → 401/403）。**禁止**盲猜、硬编码地址，或把地址写入文件/日志/评论。

**判定与回退（候选只作一次性 `--base-url` 覆盖，不 `export`、不落盘）：**

1. 先按默认优先级发一条低成本探测命令，带根级短超时避免 30s 空等：
   ```bash
   timeout 12 grape --timeout 8 tasks current --json-out; echo "rc=$?"
   ```
2. `rc=0` 且输出 JSON → 基址可达，继续正常流程。
3. `rc=124` / `base_url unreachable` / `Errno -2` / `request timeout` / `Connection refused` / `http=000` → 进入回退：只取与目标命令**同域**的 per-domain 变量作 `--base-url` 一次性覆盖重试**一次**（`--base-url` 是**根级选项，必须写在子命令之前**）：issues/comment 类用 `$GRAPE_ISSUE_BASE_URL`，`git-repo`/VCS 类用 `$GRAPE_VCS_BASE_URL`，A2A 类用 `$GRAPE_A2A_BASE_URL`。
   ```bash
   # 同域候选为空则不进本分支（不产生空值 --base-url ""），直接进入第 5 步
   [ -n "${GRAPE_VCS_BASE_URL:-}" ] && timeout 20 grape --base-url "$GRAPE_VCS_BASE_URL" git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; echo "rc=$?"
   ```
4. `$GRAPE_BASE_URL` 若为公共网关且 `tk_` 请求返回 401/403 → **跳过、不重试**，按凭据域不符处置（说明凭据已失效/域不符，不换 token、不换地址试错）。
5. 全部同域候选仍不可达 → 判平台不可用，按 `qa-troubleshooting.md`「错误排查速查」降级或如实说明，**不反复换地址试错**。

**覆盖纪律**：`--base-url` 只作用于当前命令；跨命令复用由 `RUN_BASE_URL` 锚点承载（只引用不复写，候选值不落盘、不写入脚本/日志/评论）。