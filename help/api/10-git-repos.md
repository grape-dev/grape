# Git 仓库统一接口（/api/git-repo）

> 设计：技能/第三方访问 Git 仓库资源（Issue/PR/内容/分支等）时，统一走 grape 的 Git 仓库 API。
> ⚠️ **grape `/api/repos` 是平台业务接口**（托管/同步/成员/部署 URL 等，见 02-repos.md）；**本接口 `/api/git-repo` 是 Git 仓库透传**（Issue/PR/内容/分支等由 gitcode/github/gitlab 提供）。
> **不是 GitCode 代理**：grape 侧定义**中性的 Git 资源契约**（入参/语义 provider 无关），平台差异由
> 服务端 `vcs/providers/`（§git-repo-provider-neutral-interface-design.md 查表翻译）收敛；backend 由 token `repo_key` 前缀区分。
> **契约 provider 无关：入参与语义对调用方统一，平台差异由服务端适配，调用方不感知（本文不再描述各 provider 实现细节）。**
> 认证：`get_current_user_or_api_key`（契约收录）+ 体内 `_repo_token` **强制 session**。
> scope（x-token-scope）：**全部 = `session_only`**——仅 `tk_` 会话 token（agent 专用）可用；
> `grape_` API Key / Web JWT → **403**。写操作需授权。
> Base：`{{SERVER_URL}}/api/git-repo`
> 出参当前为 **gitcode 平台实际结构**（github 逐步归一中，`raw` 兜底保留）。
> CLI：`grape git-repo <子资源>`（如 `grape git-repo branches` 对应 `GET /api/git-repo/{owner}/{repo}/branches`；
> `owner`/`repo` 由 CLI 参数传入，**命令名 ≠ 路径**，见 README「CLI 命令映射」）。

## 后端区分（Git Provider 判定）

Git provider **由认证 token 的 `repo_key` 前缀派生**（`gitcode:` / `github:`），不接受 `X-Git-Provider` / `provider` 参数
（单一信息源，见 `docs/weekly-02/git-repo-provider-from-token-design.md`）：

```
token（tk_）repo_key = gitcode:owner/repo  → GitCode 后端
token（tk_）repo_key = github:owner/repo   → GitHub 后端
```

| provider | 内部实现（`src/vcs/providers/` 注册表自动派生，新增 provider 只加模块） |
|----------|----------|
| `gitcode` | `https://gitcode.com/api/v5`（原生 `_req`）+ `providers/gitcode.py` |
| `github` | `https://api.github.com`（原生 `_github_req`）+ `providers/github.py`**（已接入；仅少数语义差异逐步归一）** |
| `gitlab` | 未来：新增 `vcs/providers/gitlab.py`（API_BASE/request/token/MAP）+ 注册 |

通用的 `Content-Type: application/json`（有 body 时）；分页 `?page=1&per_page=20`（max 100）。

---
## 1. 仓库信息

### GET /api/git-repo/{owner}/{repo}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo repo --owner {owner} --repo {repo}`（operation_id=`gitrepo_repo`，命令名 ≠ 路径，见 README「CLI 命令映射」）。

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
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo branches --owner {owner} --repo {repo}`（operation_id=`gitrepo_branches`）。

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
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo tree --owner {owner} --repo {repo} --ref {branch} --depth single|recursive`（operation_id=`gitrepo_tree`）。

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

### GET /api/git-repo/{owner}/{repo}/contents — 根目录列表
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo contents --owner {owner} --repo {repo}`（operation_id=`gitrepo_contents_root`）。

> 无尾斜杠的根路由（`gitrepo_contents_root`），等价 `contents/{path}` 的空 path：返回根目录条目数组。

**返回（200）**：条目数组（同目录列表结构）：
```json
[{"type":"dir","name":"configs","path":"configs","sha":"..."},
 {"type":"file","name":"README.md","path":"README.md","sha":"..."}]
```

---

### GET /api/git-repo/{owner}/{repo}/contents/{path}?ref={branch}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo contents --owner {owner} --repo {repo} --path {path} --ref {branch}`（operation_id=`gitrepo_contents`）。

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
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo commits --owner {owner} --repo {repo}`（operation_id=`gitrepo_commits`）。

**入参**：Path owner/repo；Query `?per_page=`（可选）、`?sha=`（可选，分支名/tag/commit sha；省略 = 默认分支）。

**版本要求（Issue #2227）**：`--sha` 需要 **grape-cli >= 0.3.3** 的构建。版本号相同也可能是
不同构建（离线 wheel 过旧），**以能力探测为准**：

```bash
grape git-repo commits --help | grep -- --sha   # 有输出 = 支持
python3 scripts/check_grape_cli_drift.py        # 漂移守卫：缺失时 exit 1，无 grape 时 SKIP
```

**降级核验（部署线 CLI 无 `--sha` 时）**：不要静默改用默认分支猜测，按下面组合旁证：

```bash
# ① PR 目标分支/head sha（pulls get 返回 base/head 的 ref 与 sha）
grape git-repo pulls get --owner {owner} --repo {repo} --number <PR> --json-out
# ② 指定 ref/view 下的文件内容（确认改动已落在目标分支）
grape git-repo contents --owner {owner} --repo {repo} --path <file> --ref <branch>
# ③ 本地 worktree 的提交历史旁证（自基线所在 ref 起）
git log origin/<branch> --oneline -30
```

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
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo labels --owner {owner} --repo {repo}`（operation_id=`gitrepo_labels_list`）。

**返回（200）**：标签数组 `[{"id":1,"name":"bug","color":"#ff0000","description":""}]`

### POST /api/git-repo/{owner}/{repo}/labels
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo labels create --owner {owner} --repo {repo} --json '{"name":"bug","color":"d73a4a"}'`（operation_id=`gitrepo_labels_create`）。

**Body（form-encoded 或 JSON）**：`name`（必填）、`color`（如 `d73a4a`，不带 `#` 的 6 位 hex；带 `#` 前缀会被自动去除）

**返回（201）**：创建后的标签对象。**错误**：400（缺 name）/ 409（已存在）/ 403。

---

## 6. 里程碑

### GET /api/git-repo/{owner}/{repo}/milestones?state=all
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo milestones --owner {owner} --repo {repo} --state all`（operation_id=`gitrepo_milestones`）。

**Query**：`state`（open/closed/all，技能用 all）

**返回（200）**：里程碑数组 `[{"id":3,"number":850012,"title":"v1.0","state":"open","description":"","due_on":null,"open_issues":3,"closed_issues":1,"created_at":"..."}]`

> Issue #1005：上游里程碑对象通常只有 `number`（如 `850012`），真实 `id` 体现在 `url` 尾部
> （`…/milestones/3` → `id=3`）。本端点（以及 milestones create/update）统一补出非空 `id`；
> `issues update --milestone_id` **优先取 `id`，同时兼容 `number`**。

**错误**：401 / 403 / 404。

---

## 7. Issues

### GET /api/git-repo/{owner}/{repo}/issues
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues --owner {owner} --repo {repo} --state open`（operation_id=`gitrepo_issues_list`）。

**入参**：Query `?state=open&page=1&per_page=50`（state: open/closed/all）

**返回（200）**：Issue 对象数组
```json
[{"id": 4312271, "number": 5, "title": "bug: ...", "state": "opened",
  "body": "desc", "labels": [{"name":"bug"}],
  "assignee": {"username":"Jason7602"}, "assignees": [...],
  "closed_at": null, "created_at": "2026-...", "milestone": null}]
```

### POST /api/git-repo/{owner}/{repo}/issues
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues create --owner {owner} --repo {repo} --json '{"title":"...","body":"...","assignee":"..."}'`（operation_id=`gitrepo_issues_create`）。

**入参 Body（中性，provider 无关）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | Issue 标题 |
| `body` | string | ✅ | Issue 正文 |
| `description` | string | 否 | 与 `body` 等价；同时提供时 `description` 优先 |
| `assignee` | string | 否 | 负责人**平台登录用户名**（login，如 `Jason7602`；非昵称/数字 id），服务端适配到各平台 |
| `priority` | int | 否 | 企业空间优先级 ID（正整数）。仅 GitCode 企业空间支持（转发为 `issue_severity`）；其它平台显式传值 422。省略=平台默认 |
| `issue_type` | string | 否 | 企业空间 Issue 类型名（非空字符串，需与空间高级 Issue 设置一致）。仅 GitCode 企业空间支持；其它平台显式传值 422。省略=平台默认 |

服务端按 provider 归一（`vcs/providers`）：gitcode 收 `{title,body,assignee,issue_severity/issue_type}`；github 收 `{title,body,assignees}`。`priority`/`issue_type` 写入后回读核验：上游 200 但未落地返回 422（附已建 Issue 号）。正文写后回读为空或不一致时先尝试补偿写入，仍不一致返回 422（`error_code=issue_body_not_applied`，附已建 Issue 号）；回读通道不可用按 #7088 口径仅告警并保留成功结果。

> **发布前一致性断言（Issue #2225 P2）**：新建 Issue 无目标号可比，比对**正文首个
> `Issue #N` 主语锚点**与当前会话任务 Issue；不一致返回 **409**（`error_code=ISSUE_ASSERT_MISMATCH`）
> 且不产生线上写入。正文无锚点放行，不阻断正常发布。该断言无放行参数；如确需为其他 Issue 建单，请在目标 Issue 自己的会话（或用户 JWT / API Key 身份）下发起。

**返回（201）**：创建后的 Issue 对象（同 GET 单个结构）。

### GET /api/git-repo/{owner}/{repo}/issues/{number}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues get --owner {owner} --repo {repo} --number {number}`（operation_id=`gitrepo_issues_get`）。

**返回（200）**：单个 Issue 对象（结构同上）。**错误**：404。

> **Issue #6086 同步缺口语义**：上游 404 但平台台账存在该 Issue 时，HTTP 状态码仍为 404，
> detail 增补 `error_code=VCS_ISSUE_MISSING` / `reason=vcs_issue_missing` / `vcs_missing=true` /
> `platform_issue` / `degradation`；平台台账也没有时原样透传普通 404（不误标同步缺口）。

### PATCH /api/git-repo/{owner}/{repo}/issues/{number}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues update --owner {owner} --repo {repo} --number {number} --json '{...}'`（operation_id=`gitrepo_issues_update`）。

**入参 Body（JSON，中性）**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `labels` | array of strings \| null | 标签。**仅字符串数组**（如 `["bug","P1"]`）可更新；非数组（含逗号分隔字符串 `"bug,P1"`）→ 422，错误信息指明期望为字符串数组（#4323）。未传 / `null` / `""` 等价「不更新」，`[]` 亦为不更新（**无法用 `[]` 清空标签**） |
| `assignee` | string | 责任人 |
| `milestone_id` | int | 里程碑 `id`（优先，取 `milestones list` 的 `id`）；兼容历史 `number` 传参。GitCode 下游解析后映射为上游 `milestone` 参数（#640/#1005） |
| `state` | string | Issue 状态迁移（对齐 GitHub `state_event`）：仅接受 `"reopen"` / `"close"`，其他取值后端返回 400 |
| `body` | string | Issue 正文（空值忽略，不影响其他字段） |

**返回（200）**：更新后的 Issue 对象。**错误**：400/404/403/409/422/502。

> **发布前一致性断言（Issue #2225）**：带 `body` 更新时，目标 Issue 号与正文主语 `Issue #N`
> 必须与当前会话任务 Issue 一致；不一致返回 **409**（`error_code=ISSUE_ASSERT_MISMATCH`）且
> 不产生线上写入。
> 元数据类更新（labels/assignee/milestone/state）不做标签一致性拦截。

> **里程碑（#640 / #1005 / #1076）**：
> - GitCode：`milestone_id` 服务端映射为上游 `milestone`（int）；PATCH 必填 `repo`+`title` 由服务端自动补齐
>   （title 缺失时 GET 回取，回取失败/为空返回 502），**仅传 `milestone_id` 也不会被上游 400 拒绝**。
> - 取值口径（#1005）：`milestone_id` **优先按 `id` 匹配**（`milestones list` 的 `id`，如 `3`），
>   未命中再按 `number` 匹配（如 `850012`）；解析后以目标里程碑的上游 `number` 写入 PATCH。
> - 失败语义（不再笼统 502）：
>   - **400**：可访问里程碑列表中找不到该 `id`/`number`（不存在或无权限查看），解析失败不会发出 PATCH；
>   - **403**：当前身份无权限（读取里程碑或写 Issue 时上游返回 403）；
>   - **422**：上游 PATCH 返回 200 但回读 `milestone` 为空 / number 与解析目标不一致（上游忽略），
>     并回滚为请求前的 milestone、回读确认；若回滚被上游静默忽略，错误文案标注「原值未恢复」。
> - **5xx 仅保留上游真实故障**：预校验/回读时上游不可用、网关或连接失败仍返回 5xx。
> - 成功时响应回显 `milestone`（`issues get` 同样回显上游 milestone 字段，并补 `id` 供 QA 断言）。
> - GitHub：`milestone_id` 语义不变（透传上游同名参数）。

### POST /api/git-repo/{owner}/{repo}/issues/{number}/close
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues close --owner {owner} --repo {repo} --number {number}`（operation_id=`gitrepo_issues_close`）。

关闭 Issue（对外关闭入口，供 grape-cli / agent 使用；无 Body）。平台适配由服务端完成，**调用方无需区分 provider**。

**返回（200）**：关闭后的 Issue 对象（`state` 为 `closed`）。
**错误**：401 / 403 / 404（Issue 不存在）/ **502（平台关闭未生效或 token 解析失败）**。

### GET/POST /api/git-repo/{owner}/{repo}/issues/{number}/comments
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues comments list --owner {owner} --repo {repo} --number {number}` / `issues comments create ... --json '{"body":"..."}'`（operation_id=`gitrepo_issues_comments_list` / `gitrepo_issues_comments_create`）。

- **GET**（Issue #4092 分页，口径与 `issues list` / `milestones` 一致）：查询参数
  `page`（1-based，默认 1）、`per_page`（默认 20，上限 100 超出夹取，`0`=显式全量）、
  `shape`（`envelope` 默认 / `array` 兼容期顶层数组）。
  服务端逐页拉全量后本地切页，**默认返回信封**：

  ```json
  {"comments": [{"id": 1, "body": "...", "user": {"username": "x"}, "created_at": "..."}],
   "total": 137, "page": 1, "per_page": 20, "has_more": true, "truncated": false}
  ```

  `total`/`has_more` 反映全量集合（长评论链不再被上游默认窗口静默截断），可一直翻页至
  `has_more=false`。`truncated=true` 表示上游翻页触顶安全上限（20 页 × 100 条），此时
  `total`/`has_more` 只描述已取到的子集——集合可能不完整，按 id 精读请改用 comments get。
  条目顺序为上游默认序（GitCode/GitHub：创建时间升序），最新评论是最后一页的最后一条。
  兼容期取旧行为用 `--shape array`（顶层数组全量，`jq '.[]'` 直接可用）。
  上游返回非数组形态（错误包络/契约漂移）→ **502** 显式报错，不静默降级为空评论列表。
- **POST**：Body `{body}`（必填）→ 返回（201）创建后的评论对象。
  > Issue 评论创建 Body 可选 `comment_source`：默认空按既有口径入代发回声台账；传
  > `external_review` 仅对以用户级身份写入的评论生效，表示外部评审输入，不作为平台自回帖
  > 回声抑制，评论区事件正常送达审核点 owner；bot 身份写入仍记账并在服务端日志留痕。
  > **Issue #6086**：VCS 侧缺号时默认返回 404 + `error_code=VCS_ISSUE_MISSING`；
  > Body 传 `allow_platform_fallback:true` 则把评论降级写入平台事件流，返回
  > `{degraded:true, storage:"platform_event", vcs_missing:true, platform_event_seq}`（不伪造 VCS 写入成功）；
  > 降级写入失败（事件流未落库）返回 **502** + `error_code=PLATFORM_FALLBACK_COMMENT_FAILED`，不伪造成功。

> **发布前一致性断言（Issue #2225 P1）**：会话任务可确定时，评论目标 Issue 与正文首个
> `Issue #N` 主语锚点必须与当前任务一致；不一致返回 **409**（`ISSUE_ASSERT_MISMATCH`）
> 且不产生线上写入。讨论区 chat 会话代发与用户 JWT / API Key 不受影响。该断言无放行参数；确需在其他 Issue 评论区发言时，请在目标 Issue 自己的会话（或用户 JWT / API Key 身份）下发起。

### GET /api/git-repo/{owner}/{repo}/issues/{number}/comments/{comment_id}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues comments get --owner {owner} --repo {repo} --number {number} --comment_id {id}`（operation_id=`gitrepo_issues_comments_get`）。

按 comment id 精读单条评论（Issue #4092：id 级取证、回执去重与「事件↔评论」对齐）。
优先走上游扁平单条端点 `/issues/comments/{id}`；该端点是**仓库范围**的，因此仅在返回对象的
Issue 归属（`issue_url` 尾段 / `issue_number` / 内嵌 `issue.number`）等于路径 `{number}` 时才采信。
归属不匹配或平台不返回归属字段（以及平台不提供该端点：404/405/501）→ 回退逐页扫描**本 Issue**
的评论直到 id 命中，**任何 provider 上都可按 id 定位**，且同仓其它 Issue 的 comment id 不会被
当成本 Issue 的评论返回。

**返回（200）**：单条评论对象（与 list 条目同结构）。
**错误**：401 / 403（权限类错误原样透传，不回退成 404）/ **404（该 Issue 上不存在该 id；若扁平端点
证明该 id 属于同仓另一 Issue，文案点名那个 Issue 号）**。

### PATCH/DELETE /api/git-repo/{owner}/{repo}/issues/{number}/comments/{comment_id}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo issues comments update --owner {owner} --repo {repo} --number {number} --comment_id {id} --json '{"body":"修正后的内容"}'` / `grape git-repo issues comments delete --owner {owner} --repo {repo} --number {number} --comment_id {id}`（operation_id=`gitrepo_issues_comments_update` / `gitrepo_issues_comments_delete`）。

- **PATCH**：Body `{body}`（必填）→ 透传 `PATCH /issues/comments/{id}` 改写 Issue 评论正文 → 返回更新后的评论对象。
- **DELETE**：透传 `DELETE /issues/comments/{id}` 删除 Issue 评论（误发评论自纠）。
- **Issue #3821 契约说明**：`--comment_id` 支持**数字 note_id（推荐，list 响应中的 `id`）**与 **create 响应返回的十六进制 `id`（兼容形态，服务端自动解析为 note_id）**；非法/不可解析 id 返回可读 422（含原因）。十六进制识别规则同 pulls comments：全 hex 字符且含 a-f 字母。

---

## 8. Pull Requests

### GET /api/git-repo/{owner}/{repo}/pulls
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls --owner {owner} --repo {repo}`（operation_id=`gitrepo_pulls_list`）。

**返回（200）**：PR 对象数组
```json
[{"id": 1, "number": 1, "title": "feat: #7 ...", "state": "opened",
  "head": {"ref": "feat/issue-7"}, "base": {"ref": "main"},
  "body": "...", "merged": false, "mergeable": true, "user": {"username":"x"},
  "created_at": "...", "html_url": "..."}]
```

### POST /api/git-repo/{owner}/{repo}/pulls
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls create --owner {owner} --repo {repo} --json '{...}'`（operation_id=`gitrepo_pulls_create`）。

**入参 Body（JSON，中性）**：

| 字段 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `title` | string | ✅ | PR 标题（如 `feat: #7 标题`） |
| `head` | string | ✅ | 源分支（push 的分支，如 `feat/issue-7`） |
| `base` | string | ✅ | 目标分支（main/master） |
| `body` | string | 否 | PR 正文 |
| `related_issue_nums` | array[int] | 否 | 关联 Issue 号 `[7, 8]` |
| `auto_close_issues` | bool | 否 | true=合并后自动关闭关联 Issue |

> 关联 Issue 的关闭由服务端按 provider 适配（gitcode 原生支持；github 自动在 body 追加 `Closes #N`）。
> **正文 `#N` 会自动关联（Issue #4951）**：平台独立扫描 PR 正文把任意 `#N` 纳入 PR↔Issue
> 关联集合，显式 `related_issue_nums` 不能约束这批正文引用。正文提及无关 Issue 时请改用
> 无编号提法（如「另一在途需求」）；若平台仍产生了超出 `related_issue_nums` 的关联，
> 返回体会带 `unexpected_related_issues` 告警。关闭集合只采纳显式 `related_issue_nums`
> （或正文声明式 `Closes/修复/关联 #N`），正文顺带提及不会触发合入关闭。
> **发布前一致性断言（Issue #2225）**：标题首个 `#N`、正文主语 `Issue #N`、`related_issue_nums`
> 必须包含当前会话任务 Issue；不一致返回 **409**（`ISSUE_ASSERT_MISMATCH`）且不产生线上写入。该断言无放行参数。

**返回（201）**：创建的 PR 对象。**错误**：400（缺 head/base）/ 404 / 403 / 409。

### GET /api/git-repo/{owner}/{repo}/pulls/{number}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls get --owner {owner} --repo {repo} --number {number}`（operation_id=`gitrepo_pulls_get`）。

**返回（200）**：单个 PR 对象（结构同上）。**错误**：404。

**Issue #7696 PR 标识三字段**：响应恒带 `source_branch` / `target_branch` / `web_url`，
分别取上游 PR 对象的 `head.ref` / `base.ref` / `html_url`（provider 原生
`source_branch` / `target_branch` / `web_url` 形态兼容读取），与 `pulls create`
返回的三字段同口径。三字段均为可空 `string | null`：上游未给出或为空值时输出**显式
`null`**（不出现空串），调用方无需回退到 create 返回值拼评论链接。

**Issue #8177 分支与 sha 字段**：响应同时恒带 `sha`，取上游 PR 的 `head.sha`（GitLab 优先
`head.sha`，缺失时依次回退顶层 `sha`/`head_sha` 与 `diff_refs.head_sha`），并与
`source_branch` / `target_branch` / `web_url` 一起经 provider 入站映射归一；上述身份字段
均为可空 `string | null`，上游未给出或为空值时输出**显式 `null`**，原有 `head` / `base`
结构保持不变。`pulls get` 另从归一结果派生四个扁平字段：`head_sha`（= `sha`）、
`base_sha`、`head_ref`（= `source_branch`）、`base_ref`（= `target_branch`），缺省时输出
空串 `""`（与身份字段的显式 `null` 形态区分）。

**Issue #6022 变更统计回填**：`changed_files`/`additions`/`deletions` 在上游未返回时由
`pulls files` 分页汇总回填（GitCode 的 `/pulls/{number}` 不返回统计；上游已返回时**零额外调用**）。
总数口径与 `pulls files` 同一规则：上游给总数→取上游值；出现短页（数据流结束）→收满条数即总数。
上游确无总数（如超 2000 文件被分页封顶、GitLab `overflow=true` 变更集被截断）或 files 拉取失败
→ 三字段**显式 `null`**，不静默回落 0，且 get 主流程仍 200。

**Issue #2324 附加字段 `merge_readiness`**：统一合并判定结果（QA hit 判定与 `pulls merge` 前置检查共用
同一实现），不改变存量字段：

```json
"merge_readiness": {
  "ready": false,
  "verdict": "not_mergeable",           // ready | not_mergeable | pending_review | unknown
  "label": "待评审/不可合入",             // 可合入 | 待评审/不可合入 | 无法判定
  "summary": "待评审/不可合入：can_merge_check 未通过（...）；approval_reviewers 为空（待指定评审人）",
  "missing": [{"code": "can_merge_check", "message": "..."}],
  "warnings": ["..."],
  "fields": {"mergeable": true, "can_merge_check": false, "...": "..."}
}
```

**组合判定口径（GitCode v5 实测层级）**：`mergeable && can_merge_check &&
approval_reviewers_required_passed`；仅当
`mergeable_state.merge_request_switch.approval_required_reviewers_count >= 1` 时才纳入评审人校验。
`None`/缺失字段显式视为不可合入并告警，禁止退化为「只看 mergeable」。

| mergeable | can_merge_check | reviewers_required_passed | required_count | approval_reviewers | 判定 |
|-----------|-----------------|---------------------------|----------------|--------------------|------|
| true | true | true | 1 | 非空 | 可合入 |
| true | true | true | 0 | 空 | 可合入（未开启评审人要求） |
| true | false | false | 1 | 空 | 待评审/不可合入：can_merge_check 未通过 + 待指定评审人 |
| true | true | false | 1 | 非空（pending） | 待评审/不可合入：必需评审人未满足 |
| true | true | false | 1 | 空 | 待评审/不可合入：待指定评审人 |
| false / 缺失 | * | * | * | * | 待评审/不可合入（缺失项告警） |

> 字段层级：`mergeable`/`can_merge_check` 在**顶层**；`approval_reviewers_required_passed` 在
> `mergeable_state`；`approval_required_reviewers_count` 在 `mergeable_state.merge_request_switch`。
> 非 GitCode provider（`mergeable_state` 为字符串枚举）返回 `verdict=unknown`，合入路径按原流程继续。

**Issue #8237 终态 PR**：已合入（`detail.state=merged`，或 `merged=true` / `merged_at` / `merged_by` 非空）时跳过合并前条件校验，返回 `verdict=merged`、`label=已合并`、`ready=true`、`missing=[]`；`detail.state=closed` 且无合并证据时返回 `verdict=closed`、`label=已关闭`、`ready=false`、`missing=[]`。终态不产出「待评审/不可合入」。`pulls merge` 前置门禁对终态同样拦截：返回 409（`gate.verdict=merged/closed`、`gate.missing=[]`），不调用上游合入端点；未合并 PR 的判定与门禁不变。

### PATCH /api/git-repo/{owner}/{repo}/pulls/{number}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls update --owner {owner} --repo {repo} --number {number} --json '{...}'`（operation_id=`gitrepo_pulls_update`）。

**入参 Body（JSON）**：`title` / `body`（会话 token 可写）；`labels` / `state` / `allow_cross_issue`（用户级字段，会话 token → 403）。

> **发布前一致性断言（Issue #2225）**：标题首个 `#N` / 正文主语 `Issue #N` 与当前会话任务
> Issue 不一致 → **409**（`ISSUE_ASSERT_MISMATCH`），不产生线上写入。该断言无放行参数；确需更新其他 Issue/PR 时，请在目标 Issue 自己的会话（或用户 JWT / API Key 身份）下发起。

> **归属判定（Issue #6383 / #6911）**：会话 token 只能改本任务 PR。任一信号成立即放行：
> PR 显式关联任务 Issue（任务绑定或会话注入的 `ISSUE_NUMBER`）、台账 `origin_task` 为本会话
> （本任务建的 PR）、head 分支为 `feat/issue-{n}`（仅会话仓）、任务 PR 绑定或会话注入的
> `PR_NUMBER` 等于目标 PR（仅会话仓）、同会话已在同一仓写过该 PR（建/改/PR 评论入台账）。
> PR 号与 Issue 号是两个独立号段：任务 PR 绑定与注入 `PR_NUMBER` 不带仓身份，只在目标仓就是
> 会话仓时采信；跨仓同号不构成归属。
>
> 关联仓的 PR 没有可核验的 Issue 锚点（任务绑定/注入 `ISSUE_NUMBER` 都未命中，且 PR 号段写
> 事件未命中）→ **403** `pr_ownership_no_task_context`，`detail.context.recognized` /
> `detail.context.unrecognized` 列出已识别/未识别的来源字段（`task_binding`、
> `task_pr_binding`、`session_issue_number`、`session_pr_number`、`session_pr_write`），
> 用于定位注入链路断点。有 Issue 锚点但上游 PR 详情读不到 → **403** `pr_ownership_unverifiable`。

**返回（200）**：更新后的 PR 对象。**错误**：403（越权/上下文缺失）、409。

### PUT /api/git-repo/{owner}/{repo}/pulls/{number}/merge
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls merge --owner {owner} --repo {repo} --number {number}`（operation_id=`gitrepo_pulls_merge`）。

**返回（200）**：`{"merged": true, "sha": "..."}`。**错误**：409（不可合并）。

**回填受控通道（Issue #7276）**：同任务回填 PR（台账 `origin_task` == 当前会话）在受控白名单内可被本任务合并，合入响应追加 `backfill:{allowed, whitelist_hit[], audit_ref}`。白名单来自环境变量 `GRAPE_BACKFILL_MERGE_WHITELIST`（`分支glob:文件glob,...;...`，缺省空 = 全部拦截，行为与现状一致）；变更文件全集含改名/迁移条目的旧路径都须命中文件白名单，base 须命中分支白名单。QA 结论门禁 / merge readiness / 冲突标记扫描 / 本链绑定均不放宽。

**Issue #2324 合入前置检查**：合入前按统一判定（与 `pulls get` 的 `merge_readiness` 同一实现）校验
`mergeable && can_merge_check && approval_reviewers_required_passed`，不满足时 409：

```json
{"detail": {"code": 409,
  "message": "merge blocked by merge readiness gate (Issue #2324): 待评审/不可合入：...",
  "gate": {"phase": "pre_merge_readiness", "verdict": "pending_review",
           "missing": [{"code": "reviewers_not_assigned", "message": "approval_reviewers 为空（待指定评审人）"}],
           "warnings": []}}}
```

**Issue #8237 终态门禁**：终态 PR（`merge_readiness.verdict=merged/closed`）同样在 `pre_merge_readiness` 阶段被拦截，返回 **409**、`gate.verdict=merged` 或 `closed`、`gate.missing=[]`，不调用上游 `PUT /pulls/{n}/merge`（`merged` 的 `ready=true` 不构成放行依据，`closed` 的 `ready=false` 同样拦截）。

### GET/POST /api/git-repo/{owner}/{repo}/pulls/{number}/comments
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls comments list --owner {owner} --repo {repo} --number {number}` / `pulls comments create ... --json '{"body":"LGTM"}'`（operation_id=`gitrepo_pulls_comments_list` / `gitrepo_pulls_comments_create`；create 仅接受 `body`，不支持 `path`/`line` 等行内定位字段）。

- **GET**：返回 PR 行内评论数组 `[{"id":1,"body":"LGTM","path":"a.py","line":5,"user":{"username":"x"},"created_at":"..."}]`
- **POST**：Body `{body}`（必填）→ 返回（201）评论对象。Issue #6615：PR 已合并时上游返回 405，本接口可回退到关联 Issue 评论端点；Issue #7056 A14：该回退默认开启（`allow_merged_fallback` 默认 true，向后兼容）。默认行为：回退到关联 Issue 评论端点并返回 `degraded=true` / `degraded_reason=pr_merged_405` / `comment_target.used=true`；此时无法解析则返回 **422** + `error_code=pr_comment_no_linked_issue`（无唯一关联 Issue）或 `pr_comment_linked_issue_unresolved`（PR 详情拉取失败）。显式传 `allow_merged_fallback=false` 时改为 fail-closed：一律返回 **422** + `error_code=pr_comment_channel_closed`（body 明确「PR 评论未写入」），用 `linked_issue_status`（`resolved`/`none`/`lookup_failed`）与 `linked_issue_error_code` 区分原因：可解析唯一关联 Issue 时 `resolved` 并附 `linked_issue`（可改投的 Issue 号）；无唯一关联 Issue 时 `none` 且 `linked_issue_error_code=pr_comment_no_linked_issue`；PR 详情拉取失败时 `lookup_failed` 且 `linked_issue_error_code=pr_comment_linked_issue_unresolved`。PR 与 Issue 号段独立，不回退到同号 Issue。Issue #7007：上述 405 fail-closed 的 422 均附带 `error_class=not_commentable`、`not_commentable=true`、`retryable=false`、`degrade_to=["linked_issue_comment","local_ledger"]`——对账侧据此直接降级到关联 Issue 或本地账本，不要重试 PR 评论。Issue #3608/#6584：上游 2xx 后按 `comment_id` 回读验证，回读不到返回 **502** + `error_code=comment_not_persisted`（含脱敏 upstream 响应摘要供诊断）。
- **PUT /pulls/{number}/comments/{discussion_id}**：标记 resolved → 更新后的评论对象。

> **发布前一致性断言（Issue #2225 P1）**：PR 评论正文首个 `Issue #N` 主语锚点与当前会话
> 任务不一致（疑似暂存被覆写）返回 **409**（`ISSUE_ASSERT_MISMATCH`）且不产生线上写入。
> PR 号与任务 Issue 号属不同号段空间，不做目标号比对；讨论区 chat 会话代发与用户
> JWT / API Key 不受影响。

### PATCH/DELETE /api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls comments update --owner {owner} --repo {repo} --number {number} --comment_id {id} --json '{"body":"修正后的内容"}'` / `grape git-repo pulls comments delete --owner {owner} --repo {repo} --number {number} --comment_id {id}`（operation_id=`gitrepo_pulls_comments_update` / `gitrepo_pulls_comments_delete`；comment_id 取 list 返回的评论 id，上游全局唯一，PR number 仅作上下文）。

- **PATCH**：Body `{body}`（必填）→ 透传 `PATCH /pulls/comments/{id}` 改写评论正文 → 返回更新后的评论对象。
  - **Issue #623 契约说明**：`--comment_id` 支持**数字 note_id（推荐，list 响应中的 `id`）**与 **create 响应返回的十六进制 `id`（兼容形态，服务端自动映射为 note_id）**——直接回用 create 响应主键不再 422；其余非法形态返回 422（明确错误信息）。十六进制识别规则：全 hex 字符且含 a-f 字母（纯数字串按 note_id 直传，向后兼容）。
- **DELETE**：透传 `DELETE /pulls/comments/{id}` 删除评论（误发评论自纠，Issue #563；delete 的 comment_id 仍为数字 note_id）。
- **create --json @file 读取失败**：CLI ≥0.3.3 已显式报错 `cannot read --json file '...'` 并以非零码退出，不再静默。

### GET /api/git-repo/{owner}/{repo}/pulls/{number}/files
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo pulls files --owner {owner} --repo {repo} --number {number}`（operation_id=`gitrepo_pulls_files`）。

**返回（200）**：`{files, _pagination}` 包装对象（**所有 provider 同一形态**；GitHub 的顶层数组、
GitLab `/merge_requests/{iid}/changes` 的 `changes[]` 均在服务端收敛/解包，客户端只读 `.files[]`）

> **契约版本 2.3.1b1（Issues #6022/#6031/#6032，2026-12-06）**：本端点响应由「顶层数组」改为上述信封。
> 迁移：`jq '.[]'` → `.files[]`；变更统计读 `_pagination.changed_files`（不可知时为 `null`）。
> 版本号未变时 CLI 会沿用缓存的旧解析器 —— 升级服务端后请 `grape refresh` 刷新契约。
```json
{"files": [{"filename": "src/a.py", "status": "modified", "additions": 10, "deletions": 2,
            "patch": {"diff": "@@ ..."}, "diff": "@@ ...", "raw_url": "..."}],
 "_pagination": {"page": 1, "per_page": 100, "changed_files": 1}}
```

- `_pagination.changed_files` 是**权威总数**，但只在总数确知时给值（单页不可臆断）：
  - provider 归一钩子给出总数（当前仅 GitLab `/changes` 单次全量可推出条数）→ 取该值；
  - `page=1` 且本页条数 **!= `per_page`** → 本页即全量（数据流已结束，或上游根本没在分页）。
    实测 GitCode v5 `pulls/{n}/files` **忽略 page/per_page**（205 文件 PR 传 per_page=100
    仍返回 205 条全量），这类平台 1 次调用即可定总数；
  - 其余——`page>1`（只见一页）、`page=1` 且恰好满 `per_page`（可能被截断）、上游响应形态不可识别、
    GitLab `overflow=true`（变更集被上游截断）——一律显式 `null`，不回落为 0，
    **禁止把页内条数当权威总数**。`_pagination` 恒含 `page`/`per_page`/`changed_files`，上游额外分页键保留。
- 注意：**没有任何上游返回 `_pagination`**（该键由本服务产生）；`page`/`per_page` 对不分页的
  provider 是空参，手动翻页只会重复拿到同一份数据。要总数请直接读 `_pagination.changed_files`
  或 `pulls get`。
- 等式（Issue #6022）：`pulls get` 的 `changed_files/additions/deletions` 在缺统计时由本端点翻页拉全后回填，
  与本端点同一总数口径，因此**当 `_pagination.changed_files` 非 `null` 时
  `pulls get.changed_files == pulls files._pagination.changed_files` 必然成立**。
  `_pagination.changed_files` 为 `null` 只表示「该单页不足以判定总数」（如 GitHub 形态 120 文件 PR：
  第 1 页满页、第 2 页仅 20 条），此时总数以 `pulls get.changed_files`（翻页拉全后的计数）为准。

### POST /api/git-repo/{owner}/{repo}/pulls/{number}/materialize
> CLI：`grape git-repo pulls materialize --owner {owner} --repo {repo} --number {number} --sha {head.sha} --dir {path}`（operation_id=`gitrepo_pulls_materialize`）。

**Query 参数**：

| 参数 | 类型 | 必填 | 说明 |
|------|------|:---:|------|
| `sha` | string | 否 | PR head sha；空 = 按 `pulls get` 当前 head 解析 |
| `dir` | string | ✅ | 目标目录（服务端绝对路径，须在工作区/临时目录或 `GRAPE_MATERIALIZE_ROOTS` 内） |

**返回（200）**：`{ok, sha, dir, files, bytes, content_digest, skipped, content_verified, measured_sha, live_head_sha, head_drift, reason}`。

每个落盘文件的内容按 git blob 对象 id 校验，必须等于树条目 sha；`content_verified` 表示全部条目都已落盘且无跳过（submodule/commit 条目计入 `skipped`）。未通过内容度量的树返回 **409**（`materialize_failed`）。`sha` 参数与实时 `pulls get` head 不一致时 `head_drift=true` 并回带 `live_head_sha`。`dir` 为空/相对路径返回 **422**（`materialize_dir_invalid`），不在允许根内返回 **403**（`materialize_dir_outside_roots`）。

---

## 10. 复盘素材聚合（Issue #5416）

### POST /api/git-repo/{owner}/{repo}/review-materials
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo review-materials --owner {owner} --repo {repo} --json @file`（operation_id=`gitrepo_review_materials`）。

一次取齐复盘四类素材（Issue / PR / 事件 / 技能）。链路含 `pr_number` 时追加 PR 评论
与事件 detail（`payload` / `result` / `agent_logs`）；不含 PR 时只取 Issue + 技能，
行为与既有 intake 一致。任一类别缺失都会在 `missing` 与 `report_markdown` 中显式提示
（缺哪类、影响哪段结论），不静默跳过。

**入参（JSON body）**

| 字段 | 类型 | 说明 |
|------|------|------|
| `issue_number` | int（必填） | 复盘目标 Issue；取 Issue 详情与评论 |
| `pr_number` | int（可选） | 链路含 PR 时填写；触发 PR 评论 + 事件 detail 双路拉取 |
| `event_seq` | int（可选） | 事件 seq；缺省时按「同 PR 最新 qa 事件 → 同 Issue 最新事件」自动解析 |
| `skills` | array（可选） | 已由调用方加载的技能文档 `{name,path,content}`，作为技能类素材并入 |
| `conclusions` | array（可选） | 复盘结论 `{text,sources}`；`sources` 取值见下表，每条结论必须声明来源 |

**素材来源 `sources`**

| 值 | 含义 |
|----|------|
| `issue_detail` | Issue 详情 |
| `issue_comment` | Issue 评论 |
| `pr_detail` | PR 详情 |
| `pr_comment` | PR 评论（含 QA 审查报告） |
| `event_detail` | 事件 detail（payload / result / agent_logs） |
| `skill_doc` | 技能文档 |

**返回（200）**

```json
{
  "repository": "owner/repo",
  "issue_number": 5416,
  "pr_number": 419,
  "event_seq": 353,
  "pr_chain": true,
  "material_count": 6,
  "sources": {
    "pr_comment": {"label": "PR 评论", "present": true, "count": 1,
                   "items": [{"source": "pr_comment", "source_label": "PR 评论",
                              "ref": "9001", "author": "qa-agent", "body": "[qa] PR 审查报告"}]}
  },
  "missing": [
    {"category": "event", "source": "event_detail", "message": "缺少事件 detail 素材…",
     "affects": ["执行过程/异常分析"]}
  ],
  "conclusions": [
    {"text": "QA 审查已通过", "sources": ["pr_comment"],
     "annotated_text": "QA 审查已通过（来源：PR 评论）"}
  ],
  "report_markdown": "# 复盘素材报告\n…"
}
```

**错误**：400（结论缺来源 `CONCLUSION_SOURCE_REQUIRED` / 未知来源 `CONCLUSION_SOURCE_UNKNOWN`）、
401、403、404。

---

## 通用错误（全接口一致）

> `detail.message` 英文；格式见 `README.md`「错误响应统一格式」。

| 码 | 含义（message 英文） | body |
|----|------|------|
| 401 | Unauthorized（缺失/无效 API Key） | `{"detail":{"code":401,"message":"Not logged in"}}` |
| 403 | Forbidden（写操作/白名单外 path/未知 provider） | `{"detail":{"code":403,"message":"Forbidden"}}` |
| 404 | Not Found（资源不存在/无权） | `{"detail":{"code":404,"message":"Not Found"}}` |
| 400 | Bad Request（参数缺失/校验失败） | `{"detail":{"code":400,"message":"Invalid parameter"}}` |
| 502 | Bad Gateway（平台 token 解析失败） | `{"detail":{"code":502,"message":"Git repository token resolve failed"}}` |
| 429 | Too Many Requests（平台限流 400/min，4000/hour） | 透传 |

> 技能迁移后：`gitcode-api-reference.md` 中 `api.gitcode.com/api/v5` → `{{SERVER_URL}}/api/git-repo/...`；认证 `$BOT_GITCODE_TOKEN` → `$GRAPE_API_TOKEN`。

---

## 9. CLI 使用样例（每接口一条）

> 语法：`grape git-repo <资源> [<动作>] --owner O --repo R [--flag ...] [--json '{...}'] [--json-out]`；
> provider 由会话 token 派生，无需传。具体子命令/flag 以 `grape git-repo <资源> --help` 为准，以下为典型用法。

| 接口 | CLI 样例 |
|------|---------|
| GET仓库 | `grape git-repo repo --owner Jason7602 --repo hello` |
| GET/branches | `grape git-repo branches --owner Jason7602 --repo hello` |
| GET/tree | `grape git-repo tree --owner Jason7602 --repo hello --ref main --depth single` |
| GET/contents 根 | `grape git-repo contents --owner Jason7602 --repo hello` |
| GET/contents/{path} | `grape git-repo contents --owner Jason7602 --repo hello --path CODEOWNERS --ref codeowner` |
| GET/commits | `grape git-repo commits --owner Jason7602 --repo hello --per-page 10`（按分支/SHA：`--sha weekly-11`，需 grape-cli >= 0.3.3） |
| GET/compare | `grape git-repo compare --owner Jason7602 --repo hello --base main --head feat/x`（单提交区间：`--base <commit>^ --head <commit>`） |
| GET/labels | `grape git-repo labels --owner Jason7602 --repo hello` |
| POST/labels | `grape git-repo labels create --owner Jason7602 --repo hello --json '{"name":"bug","color":"d73a4a"}'` |
| GET/milestones | `grape git-repo milestones --owner Jason7602 --repo hello --state all` |
| GET/issues | `grape git-repo issues --owner Jason7602 --repo hello --state open` |
| POST/issues | `grape git-repo issues create --owner Jason7602 --repo hello --json '{"title":"bug: 列表为空","body":"复现步骤...","assignee":"Jason7602"}'` |
| GET/issues/{number} | `grape git-repo issues get --owner Jason7602 --repo hello --number 5` |
| PATCH/issues/{number} | `grape git-repo issues update --owner Jason7602 --repo hello --number 5 --json '{"state":"reopen","labels":["bug"]}'` |
| POST/issues/{number}/close | `grape git-repo issues close --owner Jason7602 --repo hello --number 5` |
| GET/issues comments | `grape git-repo issues comments list --owner Jason7602 --repo hello --number 5` |
| POST/issues comments | `grape git-repo issues comments create --owner Jason7602 --repo hello --number 5 --json '{"body":"已定位原因"}'` |
| PATCH/issues comments | `grape git-repo issues comments update --owner Jason7602 --repo hello --number 5 --comment_id 202860901 --json '{"body":"更正后的内容"}'` |
| DELETE/issues comments | `grape git-repo issues comments delete --owner Jason7602 --repo hello --number 5 --comment_id 202860901` |
| GET/pulls | `grape git-repo pulls --owner Jason7602 --repo hello` |
| POST/pulls | `grape git-repo pulls create --owner Jason7602 --repo hello --json '{"title":"feat: #7","head":"feat/7","base":"main","related_issue_nums":[7],"auto_close_issues":true}' --json-out` |
| GET/pulls/{number} | `grape git-repo pulls get --owner Jason7602 --repo hello --number 7` |
| PATCH/pulls/{number} | `grape git-repo pulls update --owner Jason7602 --repo hello --number 7 --json '{"title":"feat: #7 (v2)"}'` |
| PUT/pulls/{number}/merge | `grape git-repo pulls merge --owner Jason7602 --repo hello --number 7` |
| GET/POST pulls comments | `grape git-repo pulls comments list --owner Jason7602 --repo hello --number 7` / `... comments create ... --json '{"body":"LGTM","path":"a.py","line":5}'` |
| GET/pulls/{number}/files | `grape git-repo pulls files --owner Jason7602 --repo hello --number 7` |
| DELETE/pulls/{number}/issues/{issue_number} | `grape git-repo pulls issues unlink --owner Jason7602 --repo hello --number 7 --issue-number 5` |

### PR body 提及 Issue 号的规避写法（Issue #728）

`pulls create` 在调用方未显式传 `related_issue_nums` 时，会从 body 自动提取 Issue 号建立 PR↔Issue 关联。提取前有**上下文过滤**：代码块（\`\`\` 围栏）、行内反引号、引用块（`>` 行）内的 `#N` 属非语义语境，不会被捕获；正文自然语言 `#N` 与 `Closes #` / `Related #` / `关联 #` 显式写法正常关联。

- 想在 body 里**提及但不关联**某个 Issue：把编号放进代码块或用反引号包裹，如 `` `#123` ``。
- 想确保**一定关联**：正文显式写 `Closes #N` / `Related #N` / `关联 #N`，或 create 时直接传 `related_issue_nums`（显式参数优先，不受过滤影响）。
- 已误建立的关联可用 unlink 命令解除（幂等，重复调用安全）：
  ```bash
  grape git-repo pulls issues unlink --owner Jason7602 --repo hello --number 7 --issue-number 5
  # {"unlinked": true, "pr_number": 7, "issue_number": 5, "remaining_issue_nums": [...]}
  ```
  关联不存在时返回 `unlinked=false`（幂等 no-op）；GitHub 通道无原生 PR↔Issue 关联存储，恒为 no-op。


## 6. 里程碑

### GET /api/git-repo/{owner}/{repo}/milestones?state=all
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo milestones --owner {owner} --repo {repo} --state all`（operation_id=`gitrepo_milestones`）。

**Query**：`state`（open/closed/all，技能用 all）

**返回（200）**：里程碑数组 `[{"id":3,"number":850012,"title":"v1.0","state":"open","description":"","due_on":null,"open_issues":3,"closed_issues":1,"created_at":"..."}]`

> Issue #1005：上游里程碑对象通常只有 `number`（如 `850012`），真实 `id` 体现在 `url` 尾部
> （`…/milestones/3` → `id=3`）。本端点（以及 milestones create/update）统一补出非空 `id`；
> `issues update --milestone_id` **优先取 `id`，同时兼容 `number`**。

**错误**：401 / 403 / 404。

### POST /api/git-repo/{owner}/{repo}/milestones
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo milestones create --owner {owner} --repo {repo} --json '{"title":"v1.0","due_on":"2026-11-30"}'`。

**入参**：`title`（必填）、`description`（可选）、`due_on`（GitCode/Gitee 必填；GitHub 可选）。
`due_on` 仅支持 `YYYY-MM-DD` 或 ISO8601 日期时间（GitCode 取输入串的日期部分归一，不做时区换算；GitHub 保留日期时间原样）；`2026/11/30` 等非 ISO 格式本地 400。

**返回（200/201）**：创建后的里程碑对象；写后读回确认 `due_on` 已落库并回显（读回校验仅 GitCode/GitHub 实证启用；Gitee 未实证不声明）。
**错误**：400（缺 title / due_on 缺失或格式非法）/ 422（写后回读 due_on 未落库，上游静默忽略）/ 502（回读上游不可用，写可能已成功）/ 401 / 403 / 409。

### PATCH /api/git-repo/{owner}/{repo}/milestones/{number}
> scope（x-token-scope）：**session_only**（仅 `tk_` 会话 token；API Key / JWT → 403）
> CLI：`grape git-repo milestones update --owner {owner} --repo {repo} --number {n} --json '{"due_on":"2026-11-30"}'`。

**入参**：`title`/`description`/`due_on`/`state` 均可选，**可只传变动字段**。GitCode 上游 PATCH 必填 `title`+`due_on`（实弹证据），
缺失时服务端先读回当前里程碑自动回填（当前无 due_on 则 400 要求显式提供）；Gitee 未实证同款约束，缺失字段保持原样透传（不回填）。

> **省略 state 保持现状（Issue #8708）**：非空更新未传 `state` 时，GitCode 复用同一次回填读回获取当前状态，归一化为 `open`/`closed`（`active`/`opened` → `open`）后显式回填再 PATCH，避免上游把 closed 里程碑重置为 open；读回 state 缺失/非法返回 400（fail-closed），空 body 透传且不新增读回，显式 `state` 行为不变。写后读回校验持久化 state（与 due_on 校验复用同一次读回），不一致返回 422。GitHub/Gitee 未声明该能力（未实证），保持原行为。

**返回（200）**：更新后的里程碑对象（写后读回确认并回显 `due_on`；省略 `state` 时同一次读回校验是否保持；读回校验 GitCode/GitHub 实证启用）。
**错误**：400（due_on 格式非法 / GitCode 无法回填必填字段或读回 state 缺失/非法）/ 422（回读 due_on 未落库 / 回读 state 未保持）/ 502（回读上游不可用，写可能已成功）/ 401 / 403 / 404。

---

### DELETE /api/git-repo/{owner}/{repo}/pulls/{number}/issues/{issue_number} — 解绑 PR 与 Issue 关联（operationId: gitrepo_pulls_issues_unlink）

> scope：session_only（`/api/git-repo/` 前缀族；API Key / JWT → 403）。解除该 PR 与指定 Issue 的关联登记（不改动 VCS 侧对象）。

| 入参 | `{owner}` `{repo}` `{number}` `{issue_number}` |
| 出参 | `{"unlinked": bool, "pr_number": int, "issue_number": int, "reason"?: str, "remaining_issue_nums"?: list, "pr"?: object}` |
| 返回 | 200（幂等：关联不存在或平台无原生关联时 `unlinked=false` 且附 `reason`，不报 404）；400 / 401 / 403 / 404（PR 不存在）/ 502（VCS 侧 PATCH 不可用） |
