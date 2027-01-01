# Git 仓库统一接口（/api/git-repo）

> 设计：技能/第三方访问 Git 仓库资源（Issue/PR/内容/分支等）时，统一走 grape 的 Git 仓库 API。
> ⚠️ **grape `/api/repos` 是平台业务接口**（托管/同步/成员/部署 URL 等，见 02-repos.md）；**本接口 `/api/git-repo` 是 Git 仓库透传**（Issue/PR/内容/分支等由 gitcode/github/gitlab 提供）。
> **不是 GitCode 代理**：grape 侧定义中立的 Git 仓库资源语义，backend 由请求头/参数区分（gitcode / github / gitlab，未来扩展）。
> 认证：`get_current_user_or_api_key`（API Key 用于 worker/技能）。写操作需授权。
> Base：`{{SERVER_URL}}/api/git-repo`
> 出参结构为 **gitcode 平台实际结构**（与技能 `gitcode-api-reference.md` 一致）；github/gitlab 未来映射。

## 后端区分（Git Provider 判定）

Git provider（gitcode / github）**由认证 token 的 `repo_key` 前缀派生**（`gitcode:` / `github:`），
不接受 `X-Git-Provider` / `provider` 参数（单一信息源，避免错配，见 `docs/weekly-02/git-repo-provider-from-token-design.md`）：

```
token（tk_）repo_key = gitcode:owner/repo  → GitCode 后端
token（tk_）repo_key = github:owner/repo   → GitHub 后端
```

| provider | 内部实现 |
|----------|----------|
| `gitcode` | 现状：`repo_manager_vcs` → `api.gitcode.com/api/v5` |
| `github` | 未来接入 `api.github.com` |
| `gitlab` | 未来接入 `gitlab.com/api/v4` |

通用的 `Content-Type: application/json`（有 body 时）；分页 `?page=1&per_page=20`（max 100）。

## 会话 token（`tk_`）写权限边界

agent 会话 token 的写权限按**动作**登记（`src/api/auth_caps.py::SCOPES`），路由层默认拒绝，
只放行下表动作；每个治理动作在**端点内**再做「本任务目标绑定 + 既有门禁」，权限放开不等于门禁放开。

| 动作 | 端点 | 额外约束 |
|------|------|---------|
| 建 PR | `POST /{owner}/{repo}/pulls` | 既有 release guard（标题/正文主语/关联 Issue 与任务一致） |
| 评论（建/改） | `POST/PATCH .../issues/{n}/comments`、`.../pulls/{n}/comments` | release guard |
| 建 Issue | `POST /{owner}/{repo}/issues` | release guard |
| **关本任务 Issue** | `POST /{owner}/{repo}/issues/{n}/close` | `n` 必须是本任务所属 Issue（release_guard `target` 判定，跨单需 `allow_cross_issue` 授权）；落 `git_repo_write` 审计 + INFO 日志 |
| **改 Issue 元数据 / 追加正文** | `PATCH /{owner}/{repo}/issues/{n}` | 仅 `labels`/`assignee`/`milestone_id` + 正文**只追加**（新正文必须以现值正文为前缀，读回失败 fail-closed）；`state` 变更不走元数据直写 |
| **发起 reopen 人工审批** | `PATCH /{owner}/{repo}/issues/{n}` `state=reopen` | 只对本任务 Issue 生效；登记审批单并返回 `202`（`request_id` / `status=pending_approval` / `approve_url` / `expires_at`），一次请求只接受 `state` 字段。该 Issue 归属人（或 admin）在 `approve_url` 批准后，平台以用户凭据一次性代执行 reopen，agent 不接触用户令牌；未批准/超时保持 closed。限频 1 次/分钟，短窗口超阈值拒绝并告警 |
| **合并本链 PR** | `PUT /{owner}/{repo}/pulls/{n}/merge` | PR 关联 Issue 必须包含本任务（release_guard `related` 判定）；**同一任务不得合并自己创建的 PR**（`agent_self_merge_denied`，台账 `origin_task` 判定；存量/外部 PR 无台账记录时放行并告警）；仍然要过 QA 结论门禁 / merge readiness / 冲突标记扫描 |

仍默认拒绝（需用户级凭据 `grape_` API Key 或 Web JWT，或维护者手动执行）：
删评论、清 artifacts、PR/Issue 的 `state` 改（close / 非本任务 reopen）、labels/milestones 的独立创建/更新端点、
以及**关联仓（linked repo）**上除「建 Issue / 评论 / 读」之外的一切写操作。

拒绝形状统一为 `403 + error_code`，便于 agent 直接收敛：
`issue_state_denied` / `issue_body_append_only` / `issue_body_readback_required` /
`agent_self_merge_denied`，其余治理写仍为 `takeover_governance_denied`。
reopen 审批拒绝/限频另给 `reopen_rate_limited` / `reopen_threshold_exceeded`（429）与
`reopen_approve_forbidden`（403），批准/代执行结果写 `issue_reopen_approval` 审计。

reopen 审批的固定参数（`src/domains/mgmt/approvals/__init__.py`，均为固定阈值，不提供配置项）：
- 审批单 TTL 30 分钟：Issue #6633 验收 3「未批准或超时保持 closed」；超时转 `expired`，需重新发起，避免悬空审批被事后利用。
- 发起限频 60 秒/次：Issue #6633 验收 3「如 1 次/分钟」防重试风暴。
- 防循环窗口 10 分钟、最多 3 次已批准 reopen：Issue #6633 验收 5「短窗口内 reopen 超阈值拒绝并告警」的落地阈值；第 4 次返回 429 `reopen_threshold_exceeded` 并告警。

---

## Git 传输层：clone / push 代码（不是 REST 接口）

**clone / push 不属于 `/api/git-repo` 的 REST 资源接口**——它们是 **git 协议传输（Smart HTTP）**，由 worker/agent 在本地执行 `git` 命令完成，grape 负责给出 **clone URL** 与 **传输凭据**。

### ⚠️ 两套独立认证（关键）

| 场景 | 认证方式 | token 类型 |
|------|----------|-----------|
| REST `/api/git-repo/*` | `Authorization: Bearer <grape api_key>`（三通道） | **grape API Key** |
| git 协议 clone/push | `git http.extraheader` / `GIT_ASKPASS` 注入 | **对应平台 token**（如 GitCode bot token） |

**git 协议不认 grape api_key**：`git clone` 走 smart HTTP，只接受 Basic / 自定义 header 中的**平台凭据**，不能带 grape 的 Bearer api_key。
→ **clone 只能用对应平台的 token**；REST 接口用 grape api_key，两者不互通、职权分离。

### 现状（grape 已实现，`src/runtime/repogit.py`）

- **clone URL**：`clone_url_for(repo_key)` → `https://{host}/{owner}/{repo}.git`（provider 决定 host，现仅 gitcode）。
- **凭据注入**：`Authorization: Basic base64("x-access-token:{bot_token}")` 经 `git -c http.extraheader=` 注入（不落盘、不进日志）；worker 用 `GIT_ASKPASS`（`repogit.askpass_path`）。
- **bot_token 来源**：`get_gitcode_token()`（当前 = GitCode bot token）。这意味着 **现有 clone 只能用 GitCode token**。
- **工作区机制**：
  - bare 基线 `{WORKSPACE_DIR}/{owner}/{repo}/codebase/`（每机懒建立，`fetch --prune` 刷新）；
  - Issue 级 worktree `{WORKSPACE_DIR}/{owner}/{repo}/issues/{n}/{agent_type}/`（`ensure_issue_worktree`）；
  - coding/qa/sre agent 的 cwd 即该 worktree，git commit/push 直接操作。

### 未来 GitHub / GitLab 的 clone 凭据

git 协议对每个平台用**各自的 token 传递方式**，`clone_url_for` 换 host、凭据格式随 provider 变：

| provider | clone 地址 | git 凭据传递 |
|----------|-----------|--------------|
| `gitcode`（现状） | `https://gitcode.com/{owner}/{repo}.git` | `x-access-token:<bot_token>` |
| `github`（未来） | `https://github.com/{owner}/{repo}.git` | `<username>:<PAT>` 或 `x-access-token:<PAT>` |
| `gitlab`（未来） | `https://gitlab.com/{owner}/{repo}.git` | `oauth2:<token>` 或 Basic `<用户名>:<PAT>` |

→ **clone 凭据永远按 provider 用对应平台的 token**（GitCode bot token / GitHub PAT / GitLab PAT），由 grape 内部注入，技能侧不感知平台 token；REST 层始终用 grape api_key。

### 🔒 token 不可感知设计（重点，防止 agent 泄露平台 token）

> **目标**：git 传输的**平台 token 只出现在 grape 进程内**，agent/技能**感知不到、读不到、拿不到**。agent 只负责跑 `git clone/push`，凭据由 grape 在进程外注入。

#### 现状风险点（确有泄露面，需改进）

| 注入点 | 现状 | 风险 |
|--------|------|------|
| **env 变量** `BOT_GITCODE_TOKEN` | 作为环境变量注入，SKILL 引用 `$BOT_GITCODE_TOKEN` | ⚠️ **agent `env` 可直接看到明文**；且技能被要求用它直连 GitCode（本设计要收敛的对象） |
| **askpass 脚本**（`_write_askpass`） | 在 issue_dir 写 `.git-askpass.sh`：`echo "$BOT_GITCODE_TOKEN"` | ⚠️ 脚本落 agent 工作区，`cat` 可读到（虽只读 env 引用，若 env 有值则泄露） |
| **git `-c http.extraheader`** | `Authorization: Basic base64("x-access-token:{token}")` 作命令行参数 | ⚠️ **`ps` 可看到进程参数中的 base64 token** |

#### 不可感知设计（目标态：token 仅 grape 进程内）

原则：**平台 token 不放环境变量、不落脚本文件、不进 git 命令行**。

| 方案 | 实现 | 是否达标 |
|------|------|---------|
| ① GIT_CONFIG_COUNT 注入 | 不写 token 到磁盘，启动 git 时用 env `GIT_CONFIG_COUNT/KEY/VALUE` 注入，仅对 git 子进程短暂传；不落 agent 环境 | 部分（token 仍可能被深挖） |
| ② credential helper 临时文件 | 一次性 `.git-credentials`（chmod 600，grape 私有目录）+ `GIT_ASKPASS` 指向 grape 侧锁文件 | 部分（脚本在 grape 侧，但仍需处理 agent 触达） |
| **③ grape CLI 本地执行 git（✅ 选定）** | **git 命令由 grape CLI 在本地执行**，平台 token 由 CLI 内部经 grape API 查询并在 CLI 进程内使用（不外泄、不进 agent 可读界面） | ✅ **根治**：agent 无需任何平台 token，服务端也不参与 git 执行 |

### ✅ 选定方案 ③：grape CLI 本地执行 git 命令

**原则**：git 的 clone/fetch/push 由 **grape CLI 在 agent 机器本地执行**——由于 CLI 持有 grape api_key，可通过 grape API 查询 `user_gitcode_token` / `bot_gitcode_token`，**在 CLI 进程内**注入 git 完成操作；token 不出 CLI 进程、不对外暴露、agent 无感知。

> **`grapecli git` 是 git 原生命令的透传**：`grapecli git <任意 git 子命令>` **等价于在已就绪工作区执行 git**——clone/fetch/checkout/commit/push/log/diff/status 等**全部 git 原生命令都支持**，CLI 只做三件事：
> 1. 用 `--repo/--issue` 解析 grape 工作区并执行到目录；
> 2. 注入 platform token（credential helper）；
> 3. 其余原样透传给 git。
> `git setup` 只是**便捷的就绪入口**（= 定位/复用 grape worktree → 必要则 `clone`/`fetch` → 切 `feat/issue-N` 分支），并非唯一可用命令。

**执行链**：

```
agent / 技能
   │  只调 grape CLI：grapecli git <原生git命令>（含 setup/clone/fetch/push/...）
   ▼
grape CLI（grape_cli，本地进程）
   │  内部：解析工作区 + 用 api_key 调 GET /api/repos/{o}/{r}/git-credential 取 token
   │  在 CLI 进程内以 credential helper 注入 → 执行 git
   ▼
Git 仓库（gitcode/github/gitlab）
```

- **token 获取**：CLI 通过 grape API 查询该用户/仓库当前可用的平台 git token（`GET /api/repos/{o}/{r}/git-credential`），服务端按权限返回一次性/短期凭据。
- **token 使用**：在 **grape CLI 进程内**（credential helper 返回给 git 内存使用），git 命令由 CLI 在本地 spawn；不落磁盘、不进 agent 可读文件/输出；进程结束即释放。
- **agent 隔离**：agent 只给 CLI 传仓库/分支/commit 消息；platform token 在 CLI 内部，不对外暴露。
- **服务端不跑 git**：grape 服务端只提供 token/工作区查询接口，不实际执行 git（git 传输在 agent 本地完成）。

**接口（grape 服务端，供 CLI 内部使用）**：

| 能力 | API（CLI 内部调用） | 说明 |
|------|---------------------|------|
| 查询可用 git token | `GET /api/repos/{o}/{r}/git-credential` | 按调用者权限返回 user/bot git token 的**一次性值**（或短期凭证），仅服务端→CLI 安全通道 |
| 获取工作区路径 | `GET /api/repos/{o}/{r}/workspace` | 返回工作区位置（如 worktree 路径，grape 私有能力），CLI 本地执行 |
| CLI 侧 git 透传 | `grapecli git <任何 git 原生命令>` | `--repo/--issue` 解析目录 + credential 注入，其余原样透传 git |

> ⚠️ token 经 API 返回给 CLI 有传输风险 → 建议：
> - 走已认证的 HTTPS + 一次性使用（响应读取后即失效）；
> - 或将 token 存 grape 服务端凭据库，CLI 通过 **`git credential helper` 接入** grape 端点（git 每次要凭据时才请求，token 不经 CLI 常驻内存）。这是更优路径（见下「credential helper 方案」）。

**更优实现（credential helper 接 grape）**：

```
git (本地，CLI 内) -- 缺凭据 → grape credential helper → POST/GET /api/repos/{o}/{r}/git-credential
                                                          → 返回 {username, password} → git 内存使用
```

- git 协议层在 CLI 本地执行；token 只在 git 请求凭据瞬间从 grape 服务端获取，用完即弃。
- 不落磁盘、不进 agent 可读文件。服务端可审计每次取用、限时过期。

### 技能/worker 如何使用（`grapecli git <原生 git 命令>`，不接触平台 token）

worker agent 安装 `grape-cli`，用 `GRAPE_API_TOKEN`（grape api_key）执行任意 git 命令；CLI 本地执行、token 进程内获取：

```bash
# 就绪工作区（clone/复用 + 切 Issue 分支）
grapecli git setup --repo Jason7602/hello --issue 7

# 任意 git 原生命令（全部支持）
grapecli git clone --repo Jason7602/hello .                 # 等价手写 clone（由 CLI 注入凭据）
grapecli git checkout --repo Jason7602/hello -b feat/issue-7
grapecli git add --repo Jason7602/hello src/a.py
grapecli git commit --repo Jason7602/hello -m "fix: xxx"
grapecli git push --repo Jason7602/hello feat/issue-7
grapecli git log --repo Jason7602/hello --oneline -5
grapecli git status --repo Jason7602/hello
grapecli git diff --repo Jason7602/hello
```

- `--repo` 解析工作区目录，`--issue`（可选）指定 Issue 分支；其余参数**原样透传 git**。
- agent 全程只传"仓库 + 分支 + commit 消息"，**看不到任何平台 token**。
- 文件在 grape 管理的工作区（REST `GET /api/git-repo/{o}/{r}/contents/*` 同源），git 动作统一走 `grapecli git`。

### 需要在 grape API 层暴露的能力（方案③）

| 资源/命令 | 说明 |
|------|------|
| `GET /api/repos/{o}/{r}/git-credential` | **CLI 内部**取一次性 git token（user/bot），服务端按权限返回；仅 HTTPS 安全通道、一次性失效、可审计 |
| `GET /api/git-repo/{owner}/{repo}` | 返回 `clone_url`/`http_url`/`default_branch`，供 CLI 确定 clone 地址（token 由 credential 端点提供） |
| `grapecli git <任意 git 原生命令>` | CLI 本地执行 git：`--repo/--issue` 解析目录 + credential 注入，其余原样透传（setup/clone/fetch/checkout/commit/push/log/diff/status 等全部支持） |
| `grapecli git usertoken --repo o/r` | （可选）辅助：内部打印/user 自查，非 agent 使用 |

> **边界**：方案③ 下 agent 通过 `grapecli git` 本地执行 git，platform token 只在 **CLI 进程内**（credential helper 用完即弃），不暴露给 agent；grape 服务端不实际跑 git（仅提供 token/工作区查询）。未来 GitHub/GitLab 增加时，CLI 的 credential 获取按 provider 切换即可。

---

## 1. 仓库信息

### GET /api/git-repo/{owner}/{repo}

**入参**

| 位置 | 参数 | 类型 | 说明 |
|------|------|------|------|
| Path | `owner` | string | 仓库属主 |
| Path | `repo` | string | 仓库名 |

**返回（200）**：仓库对象
```json
{
  "id": 10489208,
  "name": "hello",
  "full_name": "Jason7602/hello",
  "description": "...",
  "default_branch": "main",
  "html_url": "https://gitcode.com/Jason7602/hello",
  "clone_url": "...",
  "visibility_level": 20,
  "created_at": "..."
}
```
**错误**：401 / 403 / 404（仓库不存在或无权）。

---

## 2. 分支

### GET /api/git-repo/{owner}/{repo}/branches

**入参**：Path `{owner}`/`{repo}`（provider 由 token 派生，不传）；Query `?per_page=50`（技能用）。

**返回（200）**：分支对象数组
```json
[
  {"name": "main", "protected": false, "commit": {"id": "sha", "message": "..."}},
  {"name": "feat/issue-7", "protected": false}
]
```
**错误**：401 / 403 / 404。

---

## 3. 文件内容

### GET /api/git-repo/{owner}/{repo}/tree?ref={branch}&depth={single|recursive}

**入参**

| 参数 | 类型 | 说明 |
|------|------|------|
| `ref` | string(Query) | 分支/引用；空 → 自动解析默认分支 |
| `depth` | string(Query) | `single`（单层，默认） / `recursive`（递归，**仅 GitHub**） |

**返回（200）**：底层 `git/trees/{ref}` 结构
```json
{"tree": [
  {"type": "tree", "name": "configs", "path": "configs", "mode": "040000", "sha": "..."},
  {"type": "blob", "name": "README.md", "path": "README.md", "mode": "100644", "sha": "..."}
]}
```

> **平台差异**：GitCode 单层可用（tree+blob）；`depth=recursive` 在 **GitCode 明确不支持**（返回破碎树，
> 丢失 blob），会返回 **400 提示**；GitHub 原生支持递归（`git/trees/{sha}?recursive=1`）。

**错误**：401 / 403 / 400（GitCode 递归）/ 404。

---

### GET /api/git-repo/{owner}/{repo}/contents/{path}?ref={branch}

**入参**

| 位置 | 参数 | 类型 | 说明 |
|------|------|------|------|
| Path | `owner`/`repo`/`path` | string | 路径。**空/省略 → 根目录列表**；目录 → 该目录条目列表；文件 → 单文件 base64 内容（技能多用 `CODEOWNERS`） |
| Query | `ref` | string | 分支/引用（技能用 `ref=codeowner`） |

**返回（200）**：
- **目录/根** → 条目数组（一接口枚举仓库结构，QA/开发 agent 一步拿目录树）：
  ```json
  [{"type":"dir","name":"configs","path":"configs","sha":"..."},
   {"type":"file","name":"README.md","path":"README.md","sha":"..."}]
  ```
- **文件** → 文件对象（base64 content）：
  ```json
  {"name": "CODEOWNERS", "path": "CODEOWNERS", "size": 123,
   "sha": "sha", "content": "<base64>", "encoding": "base64",
   "type": "file", "download_url": "..."}
  ```

> **根目录列表**：`GET /api/git-repo/{owner}/{repo}/contents`（无尾斜杠的根路由
> `gitrepo_contents_root`）或 `/contents?ref=` 请求根目录，平台返回条目数组。

**错误**：401 / 403 / 404（路径不存在）。
> 提示：路径不存在时（尤其根/目录探测），可先取根目录列表确认仓库结构，避免盲目探测吃 404。

---

## 4. 提交历史

### GET /api/git-repo/{owner}/{repo}/commits

**入参**：Path owner/repo；Query `?per_page=`（可选）。

**返回（200）**：提交对象数组
```json
[{"sha": "...", "message": "...", "author": {"name": "x", "email": "x@x"},
  "committer": {"name": "x"}, "date": "2026-..."}]
```
**错误**：401 / 403 / 404。

### GET /api/git-repo/{owner}/{repo}/compare?base={base}&head={head}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo compare --owner {owner} --repo {repo} --base {base} --head {head}`（operation_id=`gitrepo_compare`）。

**入参**：Path `owner`/`repo`；Query `base`（必填，分支/tag/sha；末尾 `^` 解析第一父提交后再比较，如 `base=<sha>^&head=<sha>` 隔离单个提交）、`head`（必填，分支/tag/sha）、`page`（1-based，默认 1）、`per_page`（默认 20，上限 100，仅切分 `commits`）。

**返回（200）**：`base...head`（merge-base 到 head）区间信封：
```json
{"owner": "o", "repo": "r", "base": "main", "head": "feat/x",
 "base_sha": "...", "head_sha": "...", "merge_base_sha": "...",
 "status": "ahead", "ahead_by": 2, "behind_by": 0,
 "commits": [{"sha": "...", "message": "...", "commit": {"message": "..."},
              "files": [{"filename": "a.py", "status": "modified", "additions": 1,
                         "deletions": 1, "patch": {"diff": "@@ ..."}, "diff": "@@ ..."}],
              "files_total": 1, "files_truncated": false,
              "diff": "diff --git a/a.py b/a.py\n@@ ...", "diff_size": 48}],
 "files": [], "diff": "区间累计 unified diff ...", "file_count": 0, "diff_size": 0,
 "total_commits": 1, "omitted_commits": 0, "page": 1, "per_page": 20,
 "has_more": false, "truncated": false}
```
- **单提交隔离 vs 区间累计**：`commits[].files`/`commits[].diff` 是该提交自身的改动文件与 diff（字段与 `commits/{sha}/files` 同构，diff 为 `.patch.diff` 裸文本 + `.diff` 别名），用于 QA 按 commit 复审；顶层 `files`/`diff` 是 `base...head` 整个区间的累计变更（等同 `pulls files`/`pulls diff` 的累计语义，但不绑定 PR 号）。定位某个修复提交的改动请读 `commits[]`，不要对累计 diff 做差。
- **分页语义**：`page`/`per_page` 只切分 `commits`（保持 provider 返回顺序），且只为当前页的 commit 拉取提交详情（页内并发拉取，最多 8 个在途上游读）；`total_commits` 是 provider 返回的可访问提交数，`omitted_commits = total_commits - len(commits)`，`has_more` 表示后续页仍有提交。`commits[].files` 为该提交完整文件列表（上游单提交上限按 provider：GitCode 100、GitHub 300，触顶时 `commits[].files_truncated=true`）。
- **Provider 方言**：GitLab 走 `projects/:id/repository/compare?from=&to=` 并把 `diffs` 归一为 `files`；GitCode 请求提交详情 `show_diff=true`，仅有文件名时回退单提交 compare 补 diff。
- **截断标记**：`ahead_by > total_commits`、返回提交数达到 250 上限、区间文件数达到 provider 上限（GitCode 100 / GitHub 300）、任一 `commits[].files_truncated=true`，或上游 compare 响应自报 `truncated`（GitCode `truncated` 整数 / GitLab `compare_timeout`）时，顶层 `truncated=true`（此时不从截断的 commits 列表猜测 `head_sha`），不把被上游截断的结果当作完整集合。
- 错误：`base`/`head` 为空、`.`/`..`、含 `..` 或空白字符时本地 422（不发上游）；`base=<root>^` 无父提交返回 422 `error_code=compare_base_no_parent`；上游引用不存在等错误原样透传（404 等，不返回 200 空结果）。

---

## 5. 标签

### GET /api/git-repo/{owner}/{repo}/labels

**返回（200）**：标签数组 `[{"id":1,"name":"bug","color":"#ff0000","description":""}]`

### POST /api/git-repo/{owner}/{repo}/labels

**Body（form-encoded 或 JSON）**：`name`（必填）、`color`（如 `d73a4a`，不带 `#` 的 6 位 hex；带 `#` 前缀会被自动去除）

**返回（201）**：创建后的标签对象。**错误**：400（缺 name）/ 409（已存在）/ 403。

> **403 原因码（Issue #4992）**：labels 写需仓库维护者级权限，失败时 `detail.error_code` 二分，不再只给裸上游文案：
>
> | `error_code` | 含义 | 处置 |
> |--------------|------|------|
> | `CREDENTIAL_TYPE_UNSUPPORTED` | 上游凭据/通道类拒绝（如 GitCode APIG 网关 `CH.00000403 apig token has not permission`）——当前凭据类型不支持该端点；凭据过期/无效类文案不归此码 | 换用仓库维护者级凭据，不要重试或换用同类 token |
> | `REPO_WRITE_PERMISSION_REQUIRED` | 身份无仓库写权限（上游权限拒绝类）；`message` 尾部附可行动提示 | 由仓库维护者在仓库设置中创建/授权标签后重试；一次失败即转人工 |
> | `TOKEN_PERMISSION_INSUFFICIENT` | 上游文案未命中上述两类时的回落值（含凭据过期/无效类文案，与 401 同口径，不导向换凭据类型；分类永不比现状更差） | 同 `REPO_WRITE_PERMISSION_REQUIRED` 的人工核实路径 |
>
> **透传口径**：上游状态码（403）与 `detail.code` 恒原样透传；`detail.message` 以上游原文为主体
> （不替换、不截断）。唯一例外是 `REPO_WRITE_PERMISSION_REQUIRED` 分支——在其上游原文**尾部追加**
> 可行动提示（「维护者在仓库设置中创建/授权标签；一次失败即转人工」），原文本身仍在 message 内
> （#549/#558 契约保持）。`CREDENTIAL_TYPE_UNSUPPORTED` / `TOKEN_PERMISSION_INSUFFICIENT` 不改写 message。

---

## 6. 里程碑

### GET /api/git-repo/{owner}/{repo}/milestones?state=all

**Query**：`state`（open/closed/all，技能用 all；其他值上游 400）

**返回（200）**：里程碑数组 `[{"id":3,"number":850012,"title":"v1.0","state":"open","description":"","due_on":null,"open_issues":3,"closed_issues":1,"created_at":"..."}]`
（Issue #684：`state` 字段归一化为 `open`/`closed`，上游 `active`/`opened` 映射为 `open`——与过滤合法值口径一致）
（Issue #1005：上游不返回 `id` 时，从 `url` 尾部补出真实 `id`（`…/milestones/3` → `id=3`）；
`number` 保留用于兼容。`issues update --milestone_id` 优先取 `id`、兼容 `number`。）

**错误**：401 / 403 / 404。

### POST /api/git-repo/{owner}/{repo}/milestones

**入参 Body（JSON）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | 里程碑标题 |
| `description` | string | 否 | 描述（空值不透传） |
| `due_on` | string | 否 | 截止时间 ISO 时间戳（空值不透传） |

**返回（200/201）**：创建后的里程碑对象（含 `number`，可挂接 `issues update --milestone_id`）。
**错误**：400（缺 title 等上游校验）/ 422（title 缺失的契约校验）/ 401 / 403 / 409（标题重复）。
provider 透传（GitHub/GitCode 字段一致，Issue #632 对齐 #577）。

### PATCH /api/git-repo/{owner}/{repo}/milestones/{number}

**入参 Body（JSON）**：全字段可选（空值不透传，不影响其他字段）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `title` | string | 里程碑标题 |
| `description` | string | 描述 |
| `due_on` | string | 截止时间 ISO 时间戳 |
| `state` | string | `open`/`closed` |

> **省略 state 保持现状（Issue #8708）**：非空更新未传 `state` 时，GitCode 先读回当前里程碑并把归一化后的 `state`（`active`/`opened` → `open`）显式回填再 PATCH，避免上游把 closed 里程碑重置为 open；读回 state 缺失/非法返回 400（fail-closed），空 body 透传且不新增读回，显式 `state` 行为不变。写后读回校验持久化 state（与 due_on 校验复用同一次读回），不一致返回 422。GitHub/Gitee 未声明该能力，保持原行为。

**返回（200）**：更新后的里程碑对象（`state` 归一化为 `open`/`closed`，上游 `active` 映射为 `open`；省略 `state` 时写后读回校验是否保持）。**错误**：400（GitCode 无法回填或读回 state 缺失/非法）/ 422（写后回读 state 未保持）/ 401 / 403 / 404。

---

## 7. Issues

### GET /api/git-repo/{owner}/{repo}/issues

**入参**：Query `?state=open&page=1&per_page=50`（state: open/closed/all）

**返回（200）**：Issue 对象数组
```json
[{"id": 4312271, "number": 5, "title": "bug: ...", "state": "opened",
  "body": "desc", "labels": [{"name":"bug"}],
  "assignee": {"username":"Jason7602"}, "assignees": [...],
  "closed_at": null, "created_at": "2026-...", "milestone": null}]
```

### POST /api/git-repo/{owner}/{repo}/issues

**入参**：
- GitCode（issue-advance 风格）：Body `{repo, title, body}`（repo = 仓库名，可省略）
- gitcode 标准：Body `{title, body, assignee?}`

**入参 Body**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | Issue 标题 |
| `body` | string | ✅ | Issue 正文 |
| `description` | string | 否 | 与 `body` 等价；同时提供时 `description` 优先 |
| `assignee` | string | 否 | 负责人用户名 |
| `priority` | int | 否 | 企业空间优先级 ID（正整数）；仅 GitCode 企业空间支持（转发为 `issue_severity`），其它平台显式传值 422 |
| `issue_type` | string | 否 | 企业空间 Issue 类型名（非空字符串）；仅 GitCode 企业空间支持，其它平台显式传值 422 |

**返回（201）**：创建后的 Issue 对象（同 GET 单个结构）。请求带 `priority`/`issue_type` 时写后回读核验，上游 200 未落地返回 422（附已建 Issue 号）。正文写后回读为空或不一致时先尝试补偿写入，仍不一致返回 422（`error_code=issue_body_not_applied`，附已建 Issue 号）；回读通道不可用按 #7088 口径仅告警并保留成功结果。

> **幂等合并（Issue #7714）**：当入站来单匹配到既有开放 Issue（同题/同源），返回 **201** + 既有 Issue 对象，并增补以下增量字段：
> - `created`（bool，false）— 未实际新建
> - `merged`（bool，true）— 已合并入既有 Issue
> - `merged_into`（int）— 目标 Issue 号
> - `matched_by`（string）— 匹配依据
> - `merge_note_posted`（bool）— 合并说明是否回写成功
>
> 回读失败时返回 **502** `merged_issue_readback_failed`（附 `merged_into`/`matched_by`）。

### GET /api/git-repo/{owner}/{repo}/issues/{number}

**返回（200）**：单个 Issue 对象（结构同上）。**错误**：404。

> **Issue #6086 同步缺口语义**：上游 404 但平台台账存在该 Issue 时，HTTP 状态码仍为 404，
> detail 增补 `error_code=VCS_ISSUE_MISSING` / `reason=vcs_issue_missing` / `vcs_missing=true` /
> `platform_issue` / `degradation`；平台台账也没有时原样透传普通 404。

### PATCH /api/git-repo/{owner}/{repo}/issues/{number}

**入参 Body（JSON）**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `labels` | array of strings \| null | 标签。**仅字符串数组**（如 `["bug","P1"]`）可更新；非数组（含逗号分隔字符串 `"bug,P1"`）→ 422（#4323）。未传 / `null` / `""` 等价「不更新」，`[]` 亦为不更新（**无法用 `[]` 清空标签**）。GitCode 通道下游 join 为逗号字符串 |
| `assignee` | string | 责任人（单） |
| `assignee_ids` | array | 责任人 id 数组（implementation 风格） |
| `milestone_id` | int | 里程碑 `id`（优先，取 `milestones list` 的 `id`）；兼容历史 `number` 传参。GitCode 解析后映射为上游 `milestone`（#640/#1005） |
| `state` | string | `"close"`（**注意**：GitCode 关闭用 "close" 非 "closed"） |
| `body` | string | Issue 正文（同 POST create / PR update 的 body；空值忽略，不影响其他字段） |

**返回（200）**：更新后的 Issue 对象。**错误**：400/404/403/422/502。

> **里程碑（#640 / #1005 / #1076）**：`milestone_id` 先按 `id` 匹配、未命中再按 `number` 匹配，解析后以目标
> 里程碑的上游 `number` 写入 PATCH；解析失败（不存在/不可见）→ 400，无权限 → 403，不发出 PATCH。
> 写入前预校验，回读不一致 → 422 并回滚为请求前 milestone、回读确认（回滚被上游静默忽略时文案标注
> 「原值未恢复」）；成功时响应与 `issues get` 均回显 `milestone`（补 `id`）；只有上游真实故障
> （网关/连接/不可用）才返回 5xx。
>
> **labels 写 403 原因码（Issue #4992）**：PATCH 的 payload 含**非空** `labels` 时，403 与
> `POST /labels` 同口径二分——`CREDENTIAL_TYPE_UNSUPPORTED`（上游凭据/通道类拒绝，如
> `CH.00000403 apig token has not permission`）/ `REPO_WRITE_PERMISSION_REQUIRED`
> （身份无仓库写权限，`message` 附「需维护者在仓库设置中创建/授权标签、一次失败即转人工」提示），
> 文案未命中时回落 `TOKEN_PERMISSION_INSUFFICIENT`（含凭据过期/无效类文案，与 401 同口径）。
> 不含 `labels` 的 PATCH（body/assignee/
> milestone_id/state）403 仍为 `TOKEN_PERMISSION_INSUFFICIENT`（#4351 契约不变）。

### POST /api/git-repo/{owner}/{repo}/issues/{number}/close

关闭 Issue（对外关闭入口，供 grape-cli / agent 使用；无 Body，平台自适应复用 `VcsApiClient.close_issue`）。

| provider | 平台调用 |
|----------|----------|
| `github` | `PATCH /repos/{owner}/{repo}/issues/{number}` body `{"state":"closed"}` |
| `gitcode` | 先 `GET` 单个 Issue 取当前 `title`（PATCH 必填），再 `PATCH` body `{"state":"close","repo":"owner/repo","title":"当前标题"}`（GitCode 的值是 `close` 非 `closed`） |

**返回（200）**：关闭后的 Issue 对象（含 `"state":"closed"`）。**错误**：401/403/404/502（平台关闭未生效或 token 解析失败）。

### GET/POST /api/git-repo/{owner}/{repo}/issues/{number}/comments

- **GET**：返回评论数组 `[{"id":1,"body":"...","user":{"username":"x"},"created_at":"..."}]`
- **POST**：Body `{body}`（必填）→ 返回（201）创建后的评论对象。
  > Issue 评论创建 Body 可选 `comment_source`：默认空按既有口径入代发回声台账；传
  > `external_review` 仅对以用户级身份写入的评论生效，表示外部评审输入，不作为平台自回帖
  > 回声抑制，评论区事件正常送达审核点 owner；bot 身份写入仍记账并在服务端日志留痕。
  > **Issue #6086**：VCS 侧缺号时默认返回 404 + `error_code=VCS_ISSUE_MISSING`；
  > Body 传 `allow_platform_fallback:true` 则把评论降级写入平台事件流，返回
  > `{degraded:true, storage:"platform_event", vcs_missing:true, platform_event_seq}`；
  > 降级写入失败（事件流未落库）返回 **502** + `error_code=PLATFORM_FALLBACK_COMMENT_FAILED`，不伪造成功。

### GET/DELETE /api/git-repo/{owner}/{repo}/issues/{number}/labels

- **GET**：返回标签数组。
- **DELETE**：清除全部标签 → 返回 204（空）。

---

## 8. Pull Requests

### GET /api/git-repo/{owner}/{repo}/pulls

**返回（200）**：PR 对象数组
```json
[{"id": 1, "number": 1, "title": "feat: #7 ...", "state": "opened",
  "head": {"ref": "feat/issue-7"}, "base": {"ref": "main"},
  "body": "...", "merged": false, "mergeable": true, "user": {"username":"x"},
  "created_at": "...", "html_url": "..."}]
```

### POST /api/git-repo/{owner}/{repo}/pulls

**入参 Body（JSON）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | PR 标题（如 `feat: #7 标题`） |
| `head` | string | ✅ | 源分支（push 的分支，如 `feat/issue-7`） |
| `base` | string | ✅ | 目标分支（main/master） |
| `inner_issue_nums` | string | 否 | 关联 Issue（`owner/repo#7`） |
| `close_related_issue` | bool | 否 | true=合并后自动关闭关联 Issue |

**返回（201）**：创建的 PR 对象。**错误**：400（缺 head/base）/ 404 / 403。

### GET /api/git-repo/{owner}/{repo}/pulls/{number}

**返回（200）**：单个 PR 对象（结构同上）。**错误**：404。

> **Issue #7696（PR 标识三字段回读与 create 同构）**：响应恒带 `source_branch` / `target_branch` / `web_url`，分别取上游 PR 对象的 `head.ref` / `base.ref` / `html_url`（provider 原生 `source_branch` / `target_branch` / `web_url` 形态兼容读取），与 `pulls create` 返回的三字段同口径。三字段均为可空 `string | null`：上游未给出或为空值时输出**显式 `null`**（不出现空串）。

> **Issue #8177（分支与 sha 字段归一）**：响应同时恒带 `sha`，取上游 PR 的 `head.sha`（GitLab 优先 `head.sha`，缺失时依次回退顶层 `sha`/`head_sha` 与 `diff_refs.head_sha`），并与 `source_branch` / `target_branch` / `web_url` 一起经 provider 入站映射归一；上述身份字段均为可空 `string | null`，上游未给出或为空值时输出**显式 `null`**，原有 `head` / `base` 结构保持不变。`pulls get` 另从归一结果派生四个扁平字段：`head_sha`（= `sha`）、`base_sha`、`head_ref`（= `source_branch`）、`base_ref`（= `target_branch`），缺省时输出空串 `""`（与身份字段的显式 `null` 形态区分）。

> **Issue #5204（head 分支删除重建后的重解析）**：当 PR 的 head 同名分支被删除后重建、首次推送或 force-push，provider 可能仍返回旧 `head.sha`（只有 close→open 才刷新）。本接口会比对记录 `head.sha` 与远端 head 分支 tip：失配时用远端 tip 覆盖 `head.sha`（`head_sha_refreshed=true`、`head_sha_source=remote_branch_tip`、`recorded_head_sha=<旧值>`），并附加显式告警块：
> ```json
> {"stale": {"head_stale": true, "head_stale_reason": "head_sha_mismatch",
>            "head_branch": "feat/x", "recorded_head_sha": "f9cc220", "remote_head_sha": "92f0e9d"}}
> ```
> head 分支不存在时 `head_stale_reason=head_branch_missing`（不覆盖 sha）。远端 tip 与记录一致或无法判定时不附加 `stale`（向后兼容，不误标）。远端 tip 优先采用最近一次 push 事件记录（`GRAPE_PR_PUSH_TIP_TTL`，默认 300s），其次 branches / commits 查询。
>
> **Issue #7048（未同步标记与回源提示）**：head.sha **未**刷新时（分支缺失、tip 查询异常或无法解析）附加 `not_resynced=true` 与 `resync_hint`（提示核对分支或调用 `pulls refresh`）；成功按远端 tip 重解析时只以 `head_sha_refreshed=true` 表达，不置 `not_resynced`——两个标记互斥，消费方可据 `head_sha_refreshed` 判定「已回源」、据 `not_resynced` 判定「需回源」。
>
> **Issue #7255（缓存快照不得冒充远端 tip）**：`head_sha_source` 对可解析路径取二态——`remote_branch_tip`（来自 push 记录或实时 branches/commits 读取，可刷新 `head.sha`）与 `provider_snapshot_stale`（仅取到读侧缓存快照）。缓存快照与记录 `head.sha` 相等也不证明它就是远端 tip（两者可能一起落后分支），本接口仍会先回源实时分支：实时可用则按真实 tip 重解析；实时不可得时**保留记录 `head.sha`、不覆盖**，并附加 `head_sha_source=provider_snapshot_stale`、`head_stale_reason=provider_snapshot_stale`、`recorded_head_sha`、`remote_head_sha`（快照值）与 `not_resynced=true`。此时 `stale.head_stale_reason` 同样为 `provider_snapshot_stale`。若远端 tip 根本无法解析（详情不可取/查询异常），`head_sha_source` 与 `head_stale_reason` 取 `head_tip_unresolved`——既非实时 tip 也无缓存快照，不误标为 `provider_snapshot_stale`。
>
> `merge_readiness` 在 head.sha 重解析**之后**计算（不再基于旧快照）。provider 的 `mergeable`/`can_merge_check` 是平台内部字段、本地无法凭空重算：识别到 head 已重建后会重新读取一次 PR 详情，若 provider 已按新 tip 重解析（返回 head.sha == 远端 tip）则采纳其 `mergeable` 等字段并标记 `mergeable_source=provider_refreshed`；仍冻结旧快照时保留原值并标记 `mergeable_source=provider_snapshot_stale`（`stale` 块已显式告警，可改用 `pulls refresh`）。

> **Issue #8237（终态 PR 判定）**：`merge_readiness.verdict` 对已合入 PR 返回 `merged`（`label=已合并`、`ready=true`、`missing=[]`，识别依据 `state=merged` 或 `merged=true`/`merged_at`/`merged_by` 非空）；对已关闭且未合入 PR 返回 `closed`（`label=已关闭`、`ready=false`、`missing=[]`）；终态不再返回「待评审/不可合入」。`pulls merge` 前置门禁对终态同样拦截：返回 409（`gate.verdict=merged/closed`、`gate.missing=[]`），不调用上游合入端点；未合并 PR 的判定与门禁不变。

### POST /api/git-repo/{owner}/{repo}/pulls/{number}/refresh

**Issue #5204**：非破坏性显式刷新入口（provider 自动重解析缺失时的兜底）。重新读取 PR、按远端 head 分支 tip 重解析 `head.sha`、重算 `merge_readiness`，返回 PR 对象并附加：

```json
{"refresh": {"refreshed": true, "head_ref": "feat/x",
             "recorded_head_sha": "f9cc220", "remote_head_sha": "92f0e9d",
             "head_stale_before": {"head_stale_reason": "head_sha_mismatch"},
             "head_sha": "92f0e9d", "commits_refreshed": true,
             "commits": [{"sha": "92f0e9d", "...": "..."}], "trigger": "manual"}}
```

`refreshed` **仅在 head.sha 真正被替换为新 tip 时为 true**；仅告警不刷新（如 `head_branch_missing`）时为 false。head 重建时还会用 `compare/{base}...{head}` 重取新 tip 的 `commits` 列表（`commits_refreshed=true`，compare 不可用时为 false/null）。该入口不写远端、不关闭/重开 PR。

**触发条件摘要**：同名 head 分支删除重建、首次推送、force-push（push `after` 非零且 ≠ 记录 sha）→ push 事件记录 tip，后续 `pulls get/files` 自动重解析；若自动路径未覆盖（如 provider 分支查询滞后且无 push 记录），调用 `pulls refresh`。

### POST /api/git-repo/{owner}/{repo}/pulls/{number}/materialize

**Issue #6807**：按被审 PR head.sha 整树物化到可写目录，不依赖任何工位 gitdir 可写，供 QA 复审免手工 `git archive`。

**Query 参数**：

| 参数 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `sha` | string | 否 | PR head sha；空 = 按 `pulls get` 当前 head 解析 |
| `dir` | string | ✅ | 目标目录（服务端绝对路径，须在工作区/临时目录或 `GRAPE_MATERIALIZE_ROOTS` 内） |

**返回（200）**：

```json
{"ok": true, "sha": "<requested head>", "dir": "<absolute target>", "files": 123,
 "bytes": 456789, "content_digest": "<sha256 over path/mode/blob entries>",
 "skipped": 0, "content_verified": true,
 "measured_sha": "<git rev-parse HEAD>", "live_head_sha": "<current pulls head>",
 "head_drift": false, "reason": ""}
```

每个落盘文件的内容按 git blob 对象 id 校验，必须等于树条目 sha；`content_verified` 表示全部条目都已落盘且无跳过（submodule/commit 条目计入 `skipped`）。未通过内容度量的树不视为成功（409）。`measured_sha` 是 `.git/HEAD` 的 rev-parse 元数据（该 HEAD 由服务端按被审 sha 写入），供消费侧读 ref，不作为完整性证据。`sha` 参数与实时 `pulls get` head 不一致时 `head_drift=true` 并回带 `live_head_sha`。目标目录已存在且非空、非本 sha 的历史物化 → 409（不覆盖）。CLI 形态：`grape git-repo pulls materialize --number <N> --sha <head.sha> --dir <path>`。

### PATCH /api/git-repo/{owner}/{repo}/pulls/{number}

**入参 Body（JSON）**：`title` / `body`（会话 token 可写）；`labels` / `state` / `allow_cross_issue`（用户级字段，会话 token → 403）。

**返回（200）**：更新后的 PR 对象。

> **labels 写 403 原因码（Issue #4992）**：PR 标签通道按平台二分——GitHub 走 `PATCH /issues/{n}`
> （`pr_labels_via_issues`，见上方 Issues 节），GitCode/Gitee/GitLab 直接进 `PATCH /pulls/{n}` body。
> 两条通道的 labels 写 403 与 `POST /labels` 同口径二分（`CREDENTIAL_TYPE_UNSUPPORTED` /
> `REPO_WRITE_PERMISSION_REQUIRED` + 可行动提示 / 未命中回落 `TOKEN_PERMISSION_INSUFFICIENT`）。
> 不含 `labels` 的 PR PATCH（title/body/state）403 仍为 `TOKEN_PERMISSION_INSUFFICIENT`（#4351 契约不变）。

### PUT /api/git-repo/{owner}/{repo}/pulls/{number}/merge

**入参 Body（JSON，均可选）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `merge_method` | string | 否 | 合并方式：`merge` / `squash` / `rebase`；缺省不传（上游默认 merge） |
| `title` | string | 否 | 自定义合并提交标题，空值不透传 |

**返回（200）**：`{"merged": true, "sha": "...", "landed_sha": "...", "head_sha_at_merge": "...", "recorded_head_sha": "...", "source_branch_tip_sha": "...", "landed_sha_status": "...", "landed_sha_mismatch": false, "landed_sha_reason": "..."}`。

> **Issue #7171（landed_sha 口径）**：`landed_sha` 是**实际落树/合并的 sha**（等同上游返回的 `sha`），与
> PR 对象记录的 `head.sha` 分开回传。合入发起时本接口重读源分支 tip 作为落树基准
> （`source_branch_tip_sha`），`recorded_head_sha` 为 PR 对象记录的 head；两者不一致时
> `source_snapshot_mismatch=true` 并记录 `source_snapshot_reason=head_snapshot_stale`。
> 合入后按 `landed_sha` 与合入时刻 head（`head_sha_at_merge`）核对：sha 相同为 `matched`；
> 提交图能判定 landed 包含 head（或两者提交树相同）为内容一致（`tree_matched`）；
> landed 是 head 的祖先（落树是更旧快照）为 `mismatch`（`landed_sha_mismatch=true`，写合入
> 日志并告警）；提交树不同不单独判 `mismatch`（merge/squash/rebase 落树建立在前进的 base
> 上，tree 天然不同），无法判定为 `unverified`。提交图关系取自 compare：GitHub 用
> `ahead_by`/`behind_by`/`status`，GitCode 只有 `merge_base_commit`，按其与两个 sha 的等值
> 派生。合入日志按真实结论落 `alarmed`/`unverified`/`unknown`/`passed`，**未判定不记
> `passed`**。
> **`GRAPE_MERGE_LANDED_SHA_MODE=block`** 时，发起快照失配或源分支 tip 不可解析直接 409
> （`gate.phase=pre_merge_landed_sha`），默认 `alarm` 只告警并继续；post-merge 的 `mismatch`
> 无法回滚合入，只显式告警与回传。
> 跨仓（fork）PR 按 `head.repo` 解析源分支 tip，不落到 base 仓同名分支。
> **下游须以 `landed_sha` 为核对对象：PR 对象的 `head.sha` 不等于已合入内容**，审查、看板、
> 审计、门禁不能用 `head.sha` 代替已合入内容。
> 落树 sha 的来源随 provider 而异：合入响应同步返回 `sha`；PR 详情与合入事件仅在 provider
> 显式给出 `merge_commit_sha`/`squash_commit_sha`（含对象形态）时回填 `landed_sha`。GitCode
> 的已合并 PR 详情这些字段为空（实测 `merge_commit_sha=null`、`sha=null`），此时详情不追加
> `landed_sha`、事件按 `unknown`/`unverified` 处理，**不伪造落树 sha**。

**回填受控通道（Issue #7276）**：若调用方为 agent 会话，且目标 PR 的台账 `origin_task` 与本会话一致（同一任务回填 PR），合入会先过受控白名单「三键与」判定——同任务 **且** 变更文件全集（含改名/迁移条目的旧路径）⊆ 文件白名单 **且** `base.ref` ∈ 分支白名单。通过的合入响应在上述结构上追加 `backfill`：

```json
{"merged": true, "sha": "...",
 "backfill": {"allowed": true, "whitelist_hit": ["weekly-*", "delivery.json"], "audit_ref": "..."}}
```

- 白名单来源：环境变量 `GRAPE_BACKFILL_MERGE_WHITELIST`，格式 `分支glob:文件glob,文件glob;另一条规则`（规则间 `;` 或换行分隔，分支/文件各自逗号分隔）。
- **默认空 = 全部拦截**：未配置或解析不出规则时，同任务回填 PR 仍按原「禁止自审自合」返回 403，且不读取变更文件、不写审计（与既有行为逐字节一致）。
- 文件模式不含 `/` 时按 basename 匹配（如 `delivery.json` 命中任意目录下的同名文件）；含 `/` 时按完整路径匹配。
- 放行审计在合入成功后落终态（`pr_merge_backfill_allowed`）；拦截审计在判定 403 前落（`pr_merge_backfill_denied`）。任一键不成立即维持现行 403，QA 结论门禁 / merge readiness / 冲突标记扫描 / 本链绑定均不放宽。

**Issue #8237（终态 PR 门禁）**：`merge_readiness.verdict` 为 `merged` 或 `closed` 的终态 PR 在 `pre_merge_readiness` 阶段返回 **409**（`gate.verdict=merged/closed`、`gate.missing=[]`），不调用上游 `PUT /pulls/{n}/merge`；`merged` 的 `ready=true` 不构成放行依据。

**错误（Issue #558 透传语义）**：上游平台拒绝合并（如 PR 不可自动合并返回 405）时，本接口**透传上游真实状态码与完整错误 message**（如 405/409，`detail.message` 为上游原文，不截断）；仅代理自身异常（超时/连接失败）返回 502。

### GET/POST /api/git-repo/{owner}/{repo}/pulls/{number}/comments

- **GET**：返回 PR 行内评论数组 `[{"id":1,"body":"LGTM","path":"a.py","line":5,"user":{"username":"x"},"created_at":"..."}]`。Issue #3608：默认 `order=desc`（按时间倒序回读最新一页，`page=1` 即最新窗口）；显式 `order=asc` 保留旧升序透传行为（仅透传显式给定的分页参数）；环境变量 `GRAPE_PR_COMMENTS_ORDER_DEFAULT=asc` 可整体回切默认值（消费方过渡期通道，破坏性变更已登记 breaking_changes 第 4 条）
- **POST**：Body `{body}`（必填）→ 返回（201）评论对象。Issue #6615：PR 已合并时上游返回 405，本接口可回退到关联 Issue 评论端点；Issue #7056 A14：该回退默认开启（`allow_merged_fallback` 默认 true，向后兼容）。默认行为：回退到关联 Issue 评论端点并返回 `degraded=true` / `degraded_reason=pr_merged_405` / `comment_target.used=true`；此时无法解析则返回 **422** + `error_code=pr_comment_no_linked_issue`（无唯一关联 Issue）或 `pr_comment_linked_issue_unresolved`（PR 详情拉取失败）。显式传 `allow_merged_fallback=false` 时改为 fail-closed：一律返回 **422** + `error_code=pr_comment_channel_closed`（body 明确「PR 评论未写入」），用 `linked_issue_status`（`resolved`/`none`/`lookup_failed`）与 `linked_issue_error_code` 区分原因：可解析唯一关联 Issue 时 `resolved` 并附 `linked_issue`（可改投的 Issue 号）；无唯一关联 Issue 时 `none` 且 `linked_issue_error_code=pr_comment_no_linked_issue`；PR 详情拉取失败时 `lookup_failed` 且 `linked_issue_error_code=pr_comment_linked_issue_unresolved`。PR 与 Issue 号段独立，不回退到同号 Issue。Issue #3608/#6584：上游 2xx 后按 `comment_id` 回读验证，回读不到返回 **502** + `error_code=comment_not_persisted`（含脱敏 upstream 响应摘要供诊断）。
- **PUT /pulls/{number}/comments/{discussion_id}**：标记 resolved → 更新后的评论对象。

### GET /api/git-repo/{owner}/{repo}/pulls/{number}/files

**返回（200）**：变更文件数组
```json
[{"filename": "src/a.py", "status": "modified", "additions": 10, "deletions": 2,
  "patch": {"diff": "@@ ...", "added_lines": 10, "removed_lines": 2}, "raw_url": "..."}]
```

> **Issue #731（diff 字段路径契约）**：所有文件对象的 diff 内容**统一且仅在** `.patch.diff`（对象内字符串，含 `@@ ... @@` diff 头）。代理层已对平台差异返回做归一化（顶层 `.diff` 会并入 `.patch.diff` 并移除），下游脚本无需 `.patch.diff // .diff` 兜底；`patch` 元信息（added_lines/removed_lines/too_large 等）语义不变。
>
> **Issue #750（单次解析保证）**：`.patch.diff` **恒为裸 diff 文本字符串**（非 JSON 字符串）。平台侧的双重 JSON 编码（patch 字段本身为 `"{\"diff\":\"...\"}"` 字符串）已在代理层 `list_pull_files` 出参归一化中内层解码；裸 diff 字符串按 `{"diff": <raw>}` 包裹。下游**单次** `json.loads(输出)[i]["patch"]["diff"]` 即可直接取到 diff 文本，无需二次解析。
>
> **Issue #5204（head 失配时的显式告警）**：head 分支 tip 与记录 `head.sha` 失配时，本接口不再静默返回旧 diff：优先按 `compare/{base}...{head}` 重新取新 diff；compare 不可用时保留 provider 结果。**响应 body 恒为 Issue #6022 的 `{files, _pagination}` 信封（契约不变）**，失配与刷新状态通过响应头并列携带：`X-PR-Head-Stale: true`、`X-PR-Head-Stale-Reason: head_sha_mismatch|head_branch_missing|provider_snapshot_stale`、`X-PR-Recorded-Head-Sha`、`X-PR-Remote-Head-Sha`、`X-PR-Diff-Refreshed: true|false`。head 一致或无法判定时不带这些头。`provider_snapshot_stale` 表示只取到缓存快照（Issue #7255），不重取 diff。

---

## 通用错误（全接口一致）

> `detail.message` 英文；格式见 `README.md`「错误响应统一格式」。

| 码 | 含义（message 英文） | body |
|----|------|------|
| 401 | Unauthorized（缺失/无效 API Key） | `{"detail":{"code":401,"message":"Not logged in"}}` |
| 401 | Credential expired（仓库 bot 凭据已过期 / 密文不可解，Issue #6326） | `{"detail":{"code":401,"error_code":"CREDENTIAL_EXPIRED","provider":"gitee","repo_key":"gitee:owner/repo","stage":"expired","retryable":false,"hint":"...","action":"..."}}` |
| 403 | Forbidden（写操作/白名单外 path/未知 provider） | `{"detail":{"code":403,"message":"Forbidden"}}` |
| 404 | Not Found（资源不存在/无权） | `{"detail":{"code":404,"message":"Not Found"}}` |
| 400 | Bad Request（参数缺失/校验失败） | `{"detail":{"code":400,"message":"Invalid parameter"}}` |
| 424 | Credential not configured（无仓库 bot / 全局 bot 链均空，可自助修复） | `{"detail":{"code":424,"error_code":"CREDENTIAL_NOT_CONFIGURED","provider":"gitee","repo_key":"gitee:owner/repo","credential_source":"none","stage":"not_configured","retryable":false,"hint":"...","action":"..."}}` |
| 502 | Bad Gateway（凭据解析链路异常，可重试） | `{"detail":{"code":502,"error_code":"CREDENTIAL_RESOLVE_FAILED","provider":"gitee","repo_key":"gitee:owner/repo","stage":"resolve_failed","retryable":true,"hint":"...","action":"..."}}` |
| 429 | Too Many Requests（平台限流 400/min，4000/hour） | 透传 |

> 技能迁移后：`gitcode-api-reference.md` 中 `api.gitcode.com/api/v5` → `{{SERVER_URL}}/api/git-repo/...`；认证 `$BOT_GITCODE_TOKEN` → `$GRAPE_API_TOKEN`。


## 6. 里程碑

### GET /api/git-repo/{owner}/{repo}/milestones?state=all

**Query**：`state`（open/closed/all，技能用 all；其他值上游 400）

**返回（200）**：里程碑数组 `[{"id":3,"number":850012,"title":"v1.0","state":"open","description":"","due_on":null,"open_issues":3,"closed_issues":1,"created_at":"..."}]`
（Issue #684：`state` 字段归一化为 `open`/`closed`，上游 `active`/`opened` 映射为 `open`——与过滤合法值口径一致）
（Issue #1005：上游不返回 `id` 时，从 `url` 尾部补出真实 `id`（`…/milestones/3` → `id=3`）；
`number` 保留用于兼容。`issues update --milestone_id` 优先取 `id`、兼容 `number`。）

**错误**：401 / 403 / 404。

### POST /api/git-repo/{owner}/{repo}/milestones

**入参 Body（JSON）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | 里程碑标题 |
| `description` | string | 否 | 描述（空值不透传） |
| `due_on` | string | GitCode/Gitee ✅ / GitHub 否 | 截止日期：`YYYY-MM-DD` 或 ISO8601 日期时间（GitCode 取输入串日期部分归一，不做时区换算；GitHub 保留日期时间原样）；非法格式本地 400 |

> **due_on 格式与必填（Issue #2996）**：GitCode/Gitee 上游强制 due_on（空值 400 `due_on must not be empty`），代理层入口以可读 400 拦截；
> 非空值先做 ISO8601 + 日历日期校验（`2026/11/30`、`2026-02-30`、`2026-11-30T99:99:99Z` 等本地 400），
> GitCode 侧归一为 `YYYY-MM-DD`（ISO 时间戳上游 400），GitHub 纯日期补 `T00:00:00Z`。

**返回（200/201）**：创建后的里程碑对象（含 `number`，可挂接 `issues update --milestone_id`）；写后读回确认 `due_on` 已落库并回显落库值
（读回校验仅 GitCode/GitHub 实证启用；Gitee 未实证不声明，保留写入响应）。
**错误**：400（缺 title / due_on 格式非法等本地校验）/ 422（title 缺失的契约校验；写后回读 due_on 未落库——上游静默忽略）/ 502（回读上游不可用，写可能已成功，结果未知）/ 401 / 403 / 409（标题重复）。
provider 差异（Issue #2996 修订 #632「GitHub/GitCode 字段一致」的表述）：`due_on` 的必填约束与格式归一按 provider 能力开关执行——GitCode 取输入串日期部分归一（不做时区换算），GitHub 保留日期时间原样且可省略，Gitee 未实证不声明；其余字段三平台一致透传。

### PATCH /api/git-repo/{owner}/{repo}/milestones/{number}

**入参 Body（JSON）**：全字段可选，**可只传变动字段**（空值不透传，不影响其他字段）：

| 字段 | 类型 | 说明 |
|------|------|------|
| `title` | string | 里程碑标题（GitCode 缺失时服务端先读回自动回填；Gitee 未实证不补齐） |
| `description` | string | 描述 |
| `due_on` | string | 截止日期：`YYYY-MM-DD` 或 ISO8601 日期时间（取输入串日期部分归一，不做时区换算；GitCode 缺失时读回自动回填） |
| `state` | string | `open`/`closed`（GitCode 缺失时读回自动回填当前状态并写后校验） |

> **部分更新（Issue #2996）**：GitCode 上游 PATCH 必填 `title` + `due_on`（实弹证据：仅传 due_on 返回 400 `title must not be empty`），
> 代理层在缺失字段时先读回当前里程碑自动回填，仅传 `due_on`（或任意字段子集）不再触发上述 400；
> 当前里程碑本身无 due_on 时无法回填，返回可读 400 要求显式提供。
> Gitee 侧同款约束未实证，provider 不声明 → 缺失字段保持原样透传（不回填、不读回校验）。

> **省略 state 保持现状（Issue #8708）**：非空更新未传 `state` 时，GitCode 复用同一次回填读回获取当前状态，归一化为 `open`/`closed`（`active`/`opened` → `open`）后显式回填再 PATCH，避免上游把 closed 里程碑重置为 open；读回 state 缺失/非法返回 400（fail-closed），空 body 透传且不新增读回，显式 `state` 行为不变。写后读回校验持久化 state（与 due_on 校验复用同一次读回），不一致返回 422。GitHub/Gitee 未声明该能力（未实证），保持原行为。

**返回（200）**：更新后的里程碑对象（`state` 归一化为 `open`/`closed`，上游 `active` 映射为 `open`；写后读回确认并回显 `due_on`——GitCode/GitHub 实证启用；省略 `state` 时同一次读回校验是否保持）。
**错误**：400（due_on 格式非法 / GitCode 无法回填必填字段或读回 state 缺失/非法）/ 422（写后回读 due_on 未落库——上游静默忽略；写后回读 state 未保持）/ 502（回读上游不可用，写可能已成功，结果未知）/ 401 / 403 / 404。

---
