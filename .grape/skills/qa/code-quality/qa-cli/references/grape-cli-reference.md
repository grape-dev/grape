# Grape CLI 参考（QA-CLI 版）

> 本技能**只使用 `grape` CLI**，统一使用系统注入的 **`$GRAPE_SESSION_TOKEN`**（任务级临时，随任务/会话失效）即可操作。
> 详细指南见 `grape-cli-guidance` 技能（命令分组 / token 作用域 / 错误排查 / 反模式），本文件是 QA 审查实际用到的命令与要点。

## 核心原则（先读）

1. **命令是契约驱动的**：`grape <group> <verb> [--参数]` 由服务端 `/openapi.json`（或内置快照）动态生成。**不确定命令 → 先发现，别猜名字。**
2. **token 决定你能做什么**：`GRAPE_SESSION_TOKEN`（`tk_`）= 会话级，任务环境默认注入，覆盖本技能全部日常操作（workflows / Agent Context / git-repo）。账户/平台管理类（skills/auth/repos-managed…）对 `tk_` 返回 **403**，需 `GRAPE_API_TOKEN`（`grape_`）或 Web JWT——**本技能一般用不到**。
3. **读仓库用 `git-repo`，动工作流用 `tasks`/`a2a`，查 Issue/事件/上下文用 `issues`/`events`/`knowledge`。**
4. **结构化内容放评论，不硬改 Issue/PR 状态**：审查结论以 PR 评论 + 汇总评论落地；Issue 阶段/状态属 user 层，agent 不改。
5. **机器可读输出加 `--json-out`**；长 JSON 用 `--json @file.json`（不手拼内联）。

## 命令发现（拿不准命令名时必做）

```bash
grape --help                       # 全部命令 + 分类 + token 作用域提示
grape commands [pattern]           # 列出可调用命令；过滤：grape commands pulls
grape <group> --help               # 该组动词（含方法/body/Token scope/示例）
grape <group> <verb> --help        # 完整：参数 + Body fields + Examples
grape refresh                      # 重拉最新契约（或回退内置快照）
```

> ⚠️ **命令名以契约为准，不要猜测**：不许 `grape commands | grep pulls`（用 `grape commands pulls`）；不许凭印象拼写，契约里不存在会报 `No such command`。

## 常用命令（QA 审查实际用到）

```bash
# 取 PR 详情（配置检查：title/body/head.sha/labels/assignee/user.login）
grape git-repo pulls get --owner {owner} --repo {repo} --number {number} --json-out

# 取 PR 变更文件清单 + diff（行内评论定位用；⚠️ 出参是对象信封 {_pagination, files[]}，不是平铺数组——字段/样例/两态取数见下节「pulls files 出参」）
grape git-repo pulls files --owner {owner} --repo {repo} --number {number} --json-out

# PR 行内评论列表（审查前核对既有问题是否已修复；响应 id 与 note_id 同值，供 update/delete 的 --comment_id 使用）
grape git-repo pulls comments list --owner {owner} --repo {repo} --number {number} --json-out

# 发布问题评论（⚠️ 契约仅支持 body 字段，不支持 commit_id/path/position 行内定位字段，传入报 unknown request field(s)；
# 问题定位以 文件路径:行号 写进 body；body 以 [$AGENT_NAME] 开头）
grape git-repo pulls comments create --owner {owner} --repo {repo} --number {number} \
  --json '{"body":"[$AGENT_NAME] 🔴 Critical(src/config.py:42)：..."}'

# 发布汇总评论（仅 body，无定位字段）
# ⚠️ 405 风险：pulls comments create 可能返回 405 Method Not Allowed——GitCode v5 API 端点方法级拒绝
#   （open/merged PR 均可触发，与 PR 是否合并无关，不要归因为「PR 已合并」）→ 降级
#   issues comments create 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；
#   无关联 Issue → 结论写入 tasks complete result_text（见 qa-runbook Step 6 降级块）
grape git-repo pulls comments create --owner {owner} --repo {repo} --number {number} \
  --json '{"body":"[$AGENT_NAME] 审查报告 ..."}'

# 改写既有评论为「已修复」（契约已支持该命令，勿再假设不存在）
# 端点：PATCH /api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}
#   --comment_id 用 create/list 返回的数字 note_id（hex id 兼容，服务端自动映射）；body 必填
#   body 先落文件，统一 --json @<file> 形式提交（长文本免转义；<body_file> 用 mktemp 生成的临时文件，
#   见 qa-runbook Step 1「update 样例」）
grape git-repo pulls comments update --owner {owner} --repo {repo} --number {number} \
  --comment_id {note_id} --json @<body_file> --json-out

# 判定：update 后回读 comments list 比对 body，一致才算成功；
#   返回 {} 或回读不一致 = 未落地（{} 不得视为成功）→ 兜底 delete + create 重发
grape git-repo pulls comments delete --owner {owner} --repo {repo} --number {number} \
  --comment_id {note_id} --json-out
# ⚠️ 兜底 delete 仅限本 Agent 自己 [$AGENT_NAME] 前缀的评论；前缀不符或无前缀（他人评论）一律不删，
#   改为在汇总评论说明「已在当前 PR 修复」。完整判定链见 qa-runbook Step 1「对每条既有评论」块。

# Issue/PR 上下文（关联 Issue 判断 bug / 读评论 / 阶段与路线图）
grape issues detail --owner {owner} --repo {repo} --number {n} --json-out   # 聚合视图（含阶段/状态）
grape issues pipeline --owner {owner} --repo {repo} --number {n} --json-out # 路线图
grape git-repo issues get --owner {owner} --repo {repo} --number {n} --json-out
grape git-repo issues comments list --owner {owner} --repo {repo} --number {n} --json-out
#   ⚠️ 评论取窗能力边界（实测 grape 0.3.4 / 契约 v2.3.0a1）：只接受 --owner/--repo/--number/--json-out；**无分页**、无游标参数
#   （`--page` / `--per_page` / `--since` / `--comment_id` / `--before_id` 传入即 rc=2 `No such option`，样例里带上也照样失败）；
#   固定窗口（实测最近 20 条；上限由上游 provider 决定，不写死条数）、`created_at` 降序；出参 = **裸数组**（元素键 id/body/user/target/created_at/updated_at），
#   无 total/page/per_page/has_more 信封；**无按 id 单条读取**——`git-repo issues comments` 实列 = create/delete/list/update，
#   `--comment_id` 仅供 update/delete 改写/删除，不能用于读取；窗口外 comment id 不得由缺失反推「未发布 / 不存在」，
#   结论行标 `[degraded:comment-window]`、逐条回读记录行写 `unobserved: comment_id=…`（两层分写，不写同一行）；
#   截断判据（`git-repo issues get` 的 `.comments` 与 list 长度之差）、锚点回读三步与 `unobserved` 模板见 `qa-runbook.md`「评论取窗判据」。

# Issue 评论（body 以 [$AGENT_NAME] 开头，如 📌 关联 PR #{pr_number}）
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} \
  --json '{"body":"[$AGENT_NAME] 这是关联说明。"}'

# Issue 打标签（对应 Issue 是 bug 时 → bug,triaged；仅允许字段 labels/assignee/milestone_id/state）
grape git-repo issues update --owner {owner} --repo {repo} --number {n} \
  --json '{"labels":"bug,triaged"}'

# 仓库文件/目录读取（工作流审查证据采集；--raw 自动 base64 解码，长文可组合 --path）
grape git-repo tree --owner {owner} --repo {repo} --ref {branch} --json-out   # 目录树（先定位文件是否存在）
grape git-repo contents --owner {owner} --repo {repo} --path AGENTS.md --ref {branch} --raw
grape git-repo contents --owner {owner} --repo {repo} --path spec --raw
grape git-repo contents --owner {owner} --repo {repo} --path tests --raw
# ⚠️ --raw 仅支持文本（二进制被拒）且会补末尾换行，不能据此判断文件结尾格式，也不能直接哈希；
#    远端 blob 字节级取数/校验用 --json-out：base64 解码 content 即原始字节（size 为字节数），再本地计算哈希
#    （--json-out 的 sha 字段是 git blob SHA-1，不是文件内容 sha256）
grape git-repo contents --owner {owner} --repo {repo} --path {path} --ref {ref} --json-out \
  | python3 -c 'import base64,hashlib,json,sys;d=json.load(sys.stdin);b=base64.b64decode(d["content"]);print(len(b),hashlib.sha256(b).hexdigest())'
# 注：`grape git cat-file -p` 只是本地 git 透传（不属于 grape 契约命令；远端未 fetch 时报
#     `fatal: not a git repository`），不得用于远端 blob 字节级校验。

# 仓库信息 / 分支 / 提交（合并历史、审查门禁判断）
# ⚠️ branches / commits 的 `--json-out` 顶层都是**裸数组**（无 `branches` / `commits` 外壳键）
#    branches 元素：{"name","commit":{...},"default_branch","protected","description"}
#    commits  元素：{"sha","html_url","commit":{"author":{...},"committer":{...},"message"}}
grape git-repo repo --owner {owner} --repo {repo} --json-out
grape git-repo branches --owner {owner} --repo {repo} --per_page 100 --json-out
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out
grape git-repo commits --owner {owner} --repo {repo} --sha "feat/issue-{n}" --per_page 20 --json-out   # 按 PR 分支/head、tag 或 commit sha 过滤（缺省=默认分支）
# ⚠️ commits 的 ref 过滤用 --sha <ref>；--ref 仅适用于 contents/tree，误用于 commits 会报 No such option '--ref'

# 取值样例（可直接照抄）
grape git-repo branches --owner {owner} --repo {repo} --per_page 100 --json-out \
  | jq -r 'map(.name) | join(", ")'                            # 分支名列举
grape git-repo branches --owner {owner} --repo {repo} --per_page 100 --json-out \
  | jq -e --arg b "{branch}" '[.[].name] | index($b)'          # 分支存在性核对（jq exit 0=命中）
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out \
  | jq -r '.[] | .sha + " " + (.commit.message | split("\n")[0])'   # sha + 首行 message
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out \
  | jq -r 'length'                                             # 提交条数
# ✅ 兼容写法（结构不确定时）：if type=="array" then .[] else (.branches // .commits // [])[] end
# ❌ 负例（禁止照抄）：`.branches[]` / `.commits[]` → Cannot index array with string "branches"/"commits"

# A2A 交办 coding Agent（审查发现问题需修改时，专属命令）
grape a2a handoff --json '{"agent":"coding","payload":{...}}'

# 事件查询（A2A 编号核验）：events list 需 owner/repo；events detail 仅接受 --seq（事件台账主键口径，无 --event_id，传错报 No such option≠事件不存在）
grape events list --owner {owner} --repo {repo} --page_size 20 --json-out
grape events detail --seq {seq} --json-out   # seq 取自 a2a status --repository/--issue_number 的 events[].seq

# 审核点（pending_review）：审查通过需合入确认/用户拍板时；session_only；changed:true=成功
# --issue_id=需求卡片内部 id：PR 无关联 Issue（$GRAPE_PR_TICKET_ID 有值，$GRAPE_ISSUE_ID 不注入）用 $PR_NUMBER；
# 真实 Issue 用 $GRAPE_ISSUE_ID（为空时降级 issues detail 的 id，勿回落 PR 号）
REVIEW_ISSUE_ID="${GRAPE_PR_TICKET_ID:+$PR_NUMBER}"; REVIEW_ISSUE_ID="${REVIEW_ISSUE_ID:-${GRAPE_ISSUE_ID:-{id}}}"
PLACED_ISSUE_ID="$(grape issues pending-review --issue_id "$REVIEW_ISSUE_ID" \
  --json '{"review_points":"PR #N 审查通过，请确认是否合入","references":"PR #N"}' --json-out | jq -r '.issue_id // empty')"
# 审核通过（用户确认后）：target=done（最终合入）/ processing（继续）
# 续接 id：同轮直接用置点响应的数字 issue_id；下一轮任务不继承它，按载体重新解析
if [ -n "${PLACED_ISSUE_ID:-}" ]; then
  CONTINUE_ISSUE_ID="$PLACED_ISSUE_ID"
elif [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
  CONTINUE_ISSUE_ID="$(grape issues status get --issue_id "$GRAPE_PR_TICKET_ID" --json-out | jq -r '.id // empty')"
else
  CONTINUE_ISSUE_ID="${GRAPE_ISSUE_ID:-{id}}"
fi
grape issues review-pass --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"done","evidence":"用户确认合入（评论 id）"}'
# 审核打回（用户要求修改）：target=processing / awaiting_input
grape issues review-reject --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"processing","reason":"用户要求修改：{要点}"}'

# 任务自报完成（收尾必做，见 runbook Step 7；会话 token 自动定位任务，无需 --task_id；⚠️ 结构化字段必填，服务端据此组装 archive）
grape tasks complete --json '{
  "result_text": "结论：PR #N 审查完成。",
  "next_step": "done",
  "actions": ["代码审查 + 工作流审查", "发布问题评论 + 汇总评论", "A2A 交办 coding Agent 修复"],
  "conclusion": "PR #N 审查结论：{通过 / 需修改}；发现问题 {n} 项；A2A 交办 coding",
  "artifacts": ["PR #N 审查评论（comment id=XXXXXX）", "A2A event seq=XXXX"],
  "issue_summary": "PR #N 审查完成 | 结论 {通过/需修改} | 发现 {n} 项 | A2A {已/未}交办"
}'

# 轮询任务至终态
grape tasks wait --task-id t_xxx --timeout 120 --interval 3 --json-out
```

- 所有命令支持 `--json-out`（机器可读单行 JSON）；出参结构 = GitCode 平台实际结构。**分页能力按命令实列而异（不是全局断言）**，以 `grape git-repo <verb> --help` 为准（实测 grape 0.3.4 / 契约 v2.3.0a1）：
  - `git-repo issues list` / `git-repo pulls list` / `git-repo milestones`：`--page` + `--per_page`（真分页；`--page` 自 1 递增，本页条数 < `--per_page` 即末页）。
  - `git-repo branches` / `git-repo commits`：仅 `--per_page`（**无 `--page`**，单页内取）。
  - `git-repo issues comments list`：**无任何分页 / 游标入参**（固定窗口，实测最近 20 条；上限由上游 provider 决定，不写死条数）；`git-repo pulls comments list`：**无任何分页 / 游标入参**（窗口条数未实测，不写死条数）。能力边界见上方 comments list 注记；传分页参数只会 rc=2，不要靠试错确认。
- 契约不可达时 CLI 自动回退**内置契约快照**（`grape refresh` 显示来源）。
- **请求体必填类端点**（`tasks complete` / `feedback submit` / `a2a handoff` / `issues pending-review` 等）：不带 `--json` 时 CLI 只发空 body（`--dry-run` 可见 `body: (none)`），平台返回 **HTTP 422 `body Field required`**。即「`grape <cmd>` 裸命令」不可执行，必须按 `--help` 的 Body fields 补 `--json`（样例：`qa-runbook.md` Step 6c / Step 7）。此类 422 不是 token/权限问题，勿换凭据重试。

### pulls files 出参（信封 + 字段 + 两态取数）

`--json-out` 顶层是**对象信封**，不是文件数组（口径：grape 0.3.4 / 契约 v2.3.0a1，PR #1610 实测）：

| 层级 | 字段 | 说明 |
|------|------|------|
| 顶层 | `_pagination` / `files` | `_pagination` 为对象、`files` 为变更文件数组 |
| `_pagination` | `page` / `per_page` / `total_pages` / `changed_files` / `has_more` | 五键；`changed_files` = 本次 PR 变更文件总数 |
| `files[]` | `sha` / `filename` / `additions` / `deletions` / `blob_id` / `blob_url` / `raw_url` / `patch` / `target_branch` / `source_branch` / `source_project` / `target_project` / `diff` | 十三键（与 `changed_files` 计数一致） |
| `files[].patch` | `diff` / `old_path` / `new_path` / `a_mode` / `b_mode` / `new_file` / `renamed_file` / `deleted_file` / `too_large` / `added_lines` / `removed_lines` | **对象**；逐行 diff 在 `.patch.diff`，`files[].diff` 是整段字符串 |

```bash
F() { grape git-repo pulls files --owner {owner} --repo {repo} --number {number} --json-out; }
F | jq -r '.files[].filename'                                          # 文件名清单
F | jq '[ .files[] | .additions ] | add'                               # 新增行加总（删除行换 .deletions）
F | jq -r '.files[].patch.diff'                                        # 逐行 diff
F | jq -r 'if type=="array" then .[] else .files[] end | .filename'    # 两态兼容（0.3.3 裸数组 / 0.3.4+ 信封）
```

- ❌ `.[] | .filename` → 信封态报 `Cannot index array with string "filename"`（`.[]` 展开对象得到 `_pagination` 与 `files` 混类型 value）。
- ❌ 裸数组态 `.files[]` → 报 `Cannot index array with string "files"`；❌ `(.files // .)[]` → `//` 只兜 null/false、不兜 error，裸数组 rc=5。
- 无 jq 等价（python3）：`d=json.load(f); fs=d if isinstance(d,list) else d.get("files",[]); [x["filename"] for x in fs]; sum(x.get("additions",0) for x in fs); "".join(x.get("patch",{}).get("diff","") for x in fs)`。
- 最小样例：`{"_pagination":{"page":1,"per_page":100,"total_pages":1,"changed_files":3,"has_more":false},"files":[{"filename":"skills/qa/.../SKILL.md","additions":1,"deletions":1,"patch":{"diff":"@@ -1,4 +1,4 @@"}}]}`。

## git（本地执行，token 零暴露）

`grape git` 是 **git 原生命令透传**：**自动识别仓库**（clone 从 URL 解析，其余从当前目录 `remote.origin.url` 解析），
再用会话 token 换券成**短期平台凭据**经 `GIT_CONFIG` env 注入 git 子进程——**不进命令行、不落磁盘、agent 感知不到**。
仅 gitcode.com 宿主注入；换券失败仅告警、按本机原生行为执行。`grape git --help` 与 `git --help` 一致。

```bash
grape git status                     # 本地命令（无需凭据）
grape git log --oneline -20 --all    # 合并历史核对（工作流审查证据）
grape git show {sha} --stat          # 单 commit 涉及文件与规模（复评增量取证）
grape git show {sha}                 # 单 commit 行级 diff hunk（复评增量取证，主路径）
```

> QA 只审查不写代码：git 仅用于只读核对（合并历史、提交），**不得**修改代码/提交/推送。

## 复评增量取证命令口径（`OLD_HEAD` → `NEW_HEAD`）

> 用途：PR 复评时直接取两 sha 之间 **commit 级行级 diff**（命令来源 = runbook Step A2「复评增量核对标准序列」）。**先走主路径，`contents --ref` 双拉只作兜底。**

```bash
# ① 定位增量 commit：--sha 按 ref/tag/commit sha 过滤提交历史（缺省=默认分支），读到 OLD_HEAD 即停 → 区间 (OLD_HEAD, NEW_HEAD]
#    ⚠️ 顶层是裸数组（无 commits 外壳键），元素 {"sha","html_url","commit":{"author","committer","message"}}
#    ⚠️ ref 过滤用 --sha <ref>；--ref 只属于 contents/tree，误用于 commits 报 No such option '--ref'
#    ⚠️ 区间截取的 jq 只在 qa-runbook Step A2 ① 定义一次，本文件不重复登记
grape git-repo commits --owner {owner} --repo {repo} --sha {new_head} --per_page 100 --json-out

# ② 逐 commit 取行级 diff（主路径，git 原生只读透传）：先看规模再读 hunk
grape git show {sha} --stat   # 涉及文件 + 增删行数
grape git show {sha}          # 行级 diff hunk（@@ -a,b +c,d @@；新文件侧 +c 段即 findings 行号）

# ③ 兜底：contents --ref 双拉后本地比对（仅在下方触发条件命中时才执行）
grape git-repo contents --owner {owner} --repo {repo} --path {file} --ref {old_head} --raw
grape git-repo contents --owner {owner} --repo {repo} --path {file} --ref {new_head} --raw
```

- **字段口径**：`commits` / `branches` 的 `--json-out` 顶层均为**裸数组**（无 `commits`/`branches` 外壳键；元素字段见上「仓库信息 / 分支 / 提交」节），取值一律 `.[]`，禁写 `.commits[]` / `.branches[]`（报 `Cannot index array with string`）；`commits` 仅支持 `--per_page`（max 100），无 `--page`。
- **兜底触发条件（命中任一才走 ③，并在证据里注明原因）**：
  1. `grape git show {sha}` 报 `fatal: bad object {sha}` / `unknown revision`（本地非 git 仓库 / 浅克隆缺对象）；
  2. `commits --sha` 上游 404（实测 `HTTP 404 ... "<ref> branch or tag or commit not found"`），或返回列表不含 `OLD_HEAD`（区间 > 100 条 / 旧 head 被强推丢弃）；
  3. `pulls files` 对新增文件返回 `patch.diff` 为空（`diff_unavailable_reason=upstream_missing`，字段路径由 Issue #4104 独立跟踪），需确认该文件当前内容时。
- **不属本节口径**：平台侧 commit/compare 级 diff 端点、`pulls files --since <sha>` 均未上线（grape 仓另轨跟踪）——取证统一按上述主路径 + 兜底，不拼未上线端点。

## issues 子命令参数口径（三套）

`grape issues` 组**不是同一套传参**：照抄兄弟子命令补 `--owner`/`--repo` 会直接报 `No such option '--owner'`（逐命令 `--help` 核对于 0.3.4）。

| 口径 | 子命令 |
|------|--------|
| `--owner` + `--repo`（`detail` / `pipeline` / `events` 另需 `--number`） | `issues list` · `issues detail` · `issues create` · `issues pipeline` · `issues events` |
| **仅 `--issue_id`**（平台内部 id，不是 Issue 编号） | `issues status get` · `issues pending-review` · `issues review-pass` · `issues review-reject` · `issues awaiting-input` · `issues list attachments` |
| **仅 `--repo_key`**（仓库键，无 owner/repo） | `issues mine` |

- **判据**：报 `No such option '--owner'` → 该子命令属口径②，改传 `--issue_id`（补 `--repo` 无用、不要重试）。
- **取内部 id**：优先用注入的 `$GRAPE_ISSUE_ID`；未注入时才 `grape issues detail --owner {owner} --repo {repo} --number {number} --json-out`，返回字段是 **`issue_id`**（不是 `id`），`| jq -r '.issue_id'` 取值。
- **不重复登记**：`issues list attachments` 正文见 #4123 / #4341，审核点回读见 #4374——本文件只固化参数口径。

> **TARGET-CONTRACT-BEGIN** · comments-pagination-anchor-events-window · Issue #5043 · dep-in-transit · flip=落地判据见正文（`--help` 实列 A/B/C 参数 + 平台发布记录）

## 评论读取与事件窗口：目标契约登记（上游 dep-in-transit）

> **状态：登记（target contract），不是当前实列。** 本段登记 Issue #5043 的 A/B/C 目标契约与上游边界口径，作为上游 `grape-cli` 的承接输入。
> **上游未落地前不要按本段拼命令**：读侧仍按上文「常用命令」的实列口径执行，本段参数/子命令一律视为**尚未提供**。
> 落地判据：CLI 版本 > 0.3.4，且 `grape <组> <动词> --help` 的 Options 中实列下列参数/子命令（契约版本以平台发布记录为准，本仓无版本锚点）。

### A/B/C 目标契约

| # | 能力 | 目标命令 | 新增参数 / 出参 | 当前实列（尚未提供） |
|---|------|---------|----------------|--------------------|
| A | 评论分页 | `git-repo issues comments list` | `--page`、`--per_page`（单页上限 ≥100）；出参 `total`、`has_more` | ❌ 无任何分页入参，固定窗口（长度由上游 provider 决定，不写死条数） |
| B | 锚点回读 | `git-repo issues comments get`（本期新增子命令） | `--comment_id`（兼容数字 note_id 与 hex id）；出参为该评论原文 | comments 组无 get 子命令，仅 create / list / update / delete |
| C | 事件窗口 | `issues detail` | `--events_limit`（取最新 N 条）、`--since_seq`（取 seq > S 的增量）；出参 `has_more`、`next_seq` | events 全量返回，无窗口、无游标 |

### 验收口径（绑定上游版本达标，本仓不代偿）

- **AC1**：分页参数生效且单页上限 ≥100，翻页可完整覆盖历史（实例：#236 的 168 条评论全量可取）。
- **AC1alt**：按 `--comment_id` 取回指定评论原文，数字 note_id 与 hex id 两种形态均可。
- **AC2**：`comments list` 出参可定位每条评论 id，锚点评论可被精确回读。
- **AC3**：`--events_limit N` 返最新 N 条、`--since_seq S` 返 seq > S 增量，并带 `has_more` / `next_seq` 游标。
- **AC4**：不带新参数时行为与当前一致（向后兼容，既有调用方零破坏）。
- **AC5**：三族 `grape-cli-reference.md` 与 CLI `--help` 保持同步，drift / doc-structure 门全绿。

### 边界口径（本仓 vs 上游）

1. **本仓只登记契约、不代偿实现**：参数名与语义以本段为准转交上游；上游实测达标后，本段翻转为「有分页 / 可定锚 / 事件窗口」正式口径，并收敛进上游落地时新增的「评论读取与 id 定位」节——口径翻转与 pagination guard 断言更新、drift / doc-structure baseline 重算同批完成。
2. **翻转前**：长评论线程按上文实列口径处理——评论取 `comments list` 单页（当前实返 20 条；长度由上游决定，不写死条数）并以 Issue 评论补链；events 全量返回后自行截断。**不要**引入本段参数。
3. **翻转标记与串行门**：翻转以本段首尾可见标记 `TARGET-CONTRACT-BEGIN/END` 为锚（可见文本，非 HTML 注释，规避安全扫描的隐藏指令类误报）；三族 reference + pagination guard 断言 + drift / doc-structure baseline 同批改写，须在串行门（#1451 → #1454 → #1465 → #1467，base `weekly-11`）合入后只补差量，禁同段并行。本分支（`weekly-11-zhn`）当前无 `scripts/drift-baseline.txt` / `scripts/doc-structure-baseline.txt`，守卫含固定窗口、无分页承诺、裸数组出参等多类断言，翻转时按该分支实际文件重建。

> **TARGET-CONTRACT-END** · comments-pagination-anchor-events-window

## 错误排查

| 现象 | 含义 | 处理 |
|------|------|------|
| `HTTP 401: ... re-inject` | token 无效/过期/缺失 | 任务级 token 短命，失效属正常：说明「凭据已失效」，不尝试换 token |
| `HTTP 403: ... 不支持会话 token / use GRAPE_API_TOKEN` | 账户/平台类（D 类）拒绝会话凭据 | 本技能一般不涉及；确需时改用 `GRAPE_API_TOKEN`（`grape_`）或 Web JWT |
| `No such option '--event_id'` | 参数名写错（`events detail` 仅接受 `--seq`，事件台账主键口径） | 改用 `grape events detail --seq {seq}`；参数名错误不代表事件不存在，勿据此误判 404/不可复核 |
| `No such command 'X'. Did you mean: A, B?` | 命令名写错 | 按建议改；或 `grape commands <关键词>` 查 |
| `No such option '--owner'` | 该 `issues` 子命令只收内部 id（口径②：`status get`/`pending-review`/`review-pass`/`review-reject`/`awaiting-input`/`list attachments`） | 改传 `--issue_id`（见「issues 子命令参数口径（三套）」，内部 id 取法同节） |
| `unknown request field(s): ... allowed for ...` | `--json` 字段不在请求体允许集 | 看 `grape <group> <verb> --help` 的 Body fields |
| `HTTP 422 ... body Field required` | 该端点请求体必填，命令未带 `--json`（空 body） | 按 `--help` 的 Body fields 补 `--json` 请求体（样例见 `qa-runbook.md` Step 6c / Step 7）；不是 token/权限问题，勿换凭据重试 |
| `(path not found; try --path '' to list root)` | `contents` 路径不存在 | 先 `grape git-repo tree` / `--path ""` 看根列表定位 |
| `pulls comments create` 405 | GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，非 PR 状态问题，不要归因为「PR 已合并」） | 降级 `issues comments create` 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；无关联 Issue → 结论写入 tasks complete result_text |
| 403（无权限） | 写操作无权限 | 停止并回复「该操作需要管理员/维护者权限，请在 仓库设置中手动配置后重试」 |

## 退出码

`0` 成功 · `1` 通用/配置错误（缺 token/网络/超时） · `2` 用法错误 ·
`>=400` HTTP 状态透传（如 `401`） · `130` Ctrl+C。

## 反模式（禁止）

- ❌ 凭印象/经验拼命令名或 `--参数` —— 先 `--help` 或 `grape commands <pattern>`。
- ❌ `grape commands | grep ...` —— 用 `grape commands <pattern>`。
- ❌ `grape api ...` —— 该命令**已移除**（曾是逃生舱），一律走契约命令。
- ❌ 大 JSON 手拼内联 —— 用 `--json @file.json`。
- ❌ 用 `tk_` 会话 token 打账户/平台管理接口（会 403）—— 需要时切换 `grape_`/JWT。
- ❌ 用 `cat`/`ls`/`grep` 直接翻 workspace / Grape 系统文件采集证据 —— 一律走 `grape git-repo`（仅 `session_history.json` 例外可读）。
- ❌ 中间步骤单独发评论 —— 所有评论统一在最后合并发送。
- ❌ 靠读回 `comments list` 判定评论发布成败 —— `issues comments list` / `pulls comments list` 无 `--page`/`--per_page`（仅 `--owner`/`--repo`/`--number`/`--json-out`），默认仅第 1 页约 20 条、出参无 `_pagination`，评论数超一页必然读不回新评论（不是发布失败）；发布成功判据 = `comments create --json-out` 返回的**非空 `id`**，也不要试不存在的分页参数（复核序列见 `qa-runbook.md` Step 6）。

## 安全与边界（必须遵守）

1. **只用系统注入的 `$GRAPE_SESSION_TOKEN`**：不得从数据库、配置文件、日志、历史、环境变量
   中寻找/猜测其他 token。
2. **禁止访问 Grape 内部数据**：不得读取 `data/sessions.db`、`user_accounts`、`managed_repos`、
   `configs/`（含 `global-bot-token.json` 等）等 Grape 内部基础设施（`data/workspaces/` 项目知识文档除外）。
3. **403/无权限**：立即停止并回复用户「该操作需要管理员/维护者权限，请在 仓库设置中手动配置后重试」，
   不要尝试其他 token 或绕行手段。
4. **401（token 失效）**：任务级 token 短命，失效属正常；说明凭据已失效即可，不尝试替换。
5. **接口缺失 / token 失效**：直接输出**任务无法完成的理由**，不要探索其它无关的 token。
6. **不写 token 到任何文件/日志/评论/工具调用之外的地方**。

> 临时目录：见仓库根 `references/temp-dir-snippet.md`；本节 `"$RUN/c.json"` 是片段取得的**本次运行唯一目录**下的文件——块首先执行下方片段取 `TMP`/`RUN`，禁止写死 `/tmp` 或固定临时文件名。

```bash
# --- 临时目录统一片段（references/temp-dir-snippet.md）---
TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
[ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
if ! ( : > "$TMP/.grape-write-probe.$$" ) 2>/dev/null; then
  TMP="$(mktemp -d)" || exit 1
fi
rm -f "$TMP/.grape-write-probe.$$" 2>/dev/null
RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
# --- 片段结束：后续临时文件一律写 "$RUN/..." ---
```

## L0 锚点新鲜度判定（跨通道回执必读）

> 走定位链之前先判一件事：**这个锚点还能不能说事**。锚点 = 派发内容里的 comment id，或评论 body 首行时间戳。
> 判定前置（grape 0.3.4 / 契约 v2.3.0a1 实测）：`git-repo issues comments list` 只收 `--owner` / `--repo` / `--number` / `--json-out`，
> **无分页 / 无游标 / 无 total**，出参是裸数组；窗口条数是**实测量**（实测最近 20 条，非契约常量，不得当保证值 / 上限）；
> comments 族**无 `get`**，窗口外 comment id 无法单条读取。所以「锚点不在窗口里」有两种完全不同的含义——
> 已被覆盖 或 窗口读不到，先判态再说话。

### 四态（与三态名显式映射：四态是超集，两套命名并存、不互斥）

> 三态名 `HIT` / `OUT_OF_WINDOW` / `UNOBSERVED` 的出处是 **#1736**（head `feat/issue-5627`，base `main`）；
> 本分支 `skills/` 全域尚无该词表定义，本文按 #1736 口径引用、只作兼容名，**待 #1736 合入 `weekly-*` 后以那边定义为准映射**。
> 在本分支内查不到三态名定义属预期，不得据此判本段无依据。

| 态 | 判据 | 唯一允许动作 |
|----|------|--------------|
| `FRESH`（= `HIT`） | 锚点 id ∈ 窗口 | 允许按锚点复量（L0 不得拦住正常复量） |
| `STALE`（= `OUT_OF_WINDOW`） | 锚点 ∉ 窗口 ∧ `.comments` > 窗口长度 ∧（锚点 id < 窗口最小 id ∨ 锚点 `created_at` 更旧） | **禁止按旧锚点复量**、**禁止判「未回执 / 未处理」**；只允许重锚到窗口内最新回执或 `issues events` 回溯，结论标 `[degraded:comment-window]` 并写明定位窗口（条数 + `created_at` 区间） |
| `FULL` | 锚点 ∉ 窗口 ∧ `.comments` **严格等于**窗口长度 | 既不判「已覆盖」也不判「未回执」；改**复核寻址口径**（`--number` 编号 vs `--issue_id` 内部 id 混用是主因） |
| `UNKNOWN`（= `UNOBSERVED`） | 锚点 ∉ 窗口 ∧（`.comments` 不可得 ∨ `comments list` 非 0 退出） | 不得给覆盖结论；标 `[degraded:comment-window]`，逐条回读记录行写 `unobserved: <原因>`（两者分层，不写同一行，不引入第三种命名） |

判据优先级：id 单调性优先（窗口内 id 与 `created_at` 实测同序）；锚点带时间戳时用 `created_at` 交叉校验，
二者不一致按 `STALE` 保守处理；不据单一判据下结论。`FULL` 用**严格相等** `$w == $t`——写 `>=` 会把退化值读成全量。

### 判定命令（照抄；窗口条数写实测量，不写常量）

```bash
ANCHOR_ID=<派发内容里的 comment id>
ANCHOR_TS=<可选：锚点时间戳，无则留空>
TOTAL=$(grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out 2>/dev/null | jq -r '.comments | numbers' 2>/dev/null)
grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out > "$RUN/c.json" 2>/dev/null; LIST_RC=$?
case "$ANCHOR_ID" in ''|*[!0-9]*) ANCHOR_OK=0 ;; *) ANCHOR_OK=1 ;; esac
if [ "$LIST_RC" -ne 0 ] || [ -z "$TOTAL" ] || [ "$ANCHOR_OK" -eq 0 ]; then
  echo "UNKNOWN: 窗口不可观测（list rc=${LIST_RC}，.comments=${TOTAL:-不可得}，锚点=${ANCHOR_ID:-空}）→ 不得给覆盖结论；[degraded:comment-window] / unobserved: comment-window"
else
  jq -r --argjson a "$ANCHOR_ID" --argjson t "$TOTAL" --arg ts "${ANCHOR_TS:-}" '(length) as $w | ([.[].id]|min) as $minid | (map(.created_at)|min) as $oldest
    | if ([.[].id]|index($a)) != null then "FRESH: 锚点在窗口内 → 允许按锚点复量"
      elif $w < $t and ($a < $minid or ($ts != "" and $ts < $oldest)) then "STALE: 窗口 \($w)/\($t)，锚点 \($a) 出窗（\(if $a < $minid then "id < 窗口最小 id \($minid)" else "created_at \($ts) < 窗口最旧 \($oldest)" end)）→ 禁止复量、禁止判「未回执」；重锚或 issues events 回溯；[degraded:comment-window]；定位窗口=\($w) 条 / \($oldest) ~ \(.[0].created_at)"
      elif $w == $t then "FULL: 窗口即全量 \($w)/\($t)，锚点不可达 → 既不判「已覆盖」也不判「未回执」；复核寻址口径（--number vs issue_id）"
      else "UNKNOWN: 截断但锚点 id ≥ 窗口最小 id → 不可判定；[degraded:comment-window] / unobserved:" end' "$RUN/c.json"
fi
```

- **L2 回溯（仅当前 token 归属仓可用）**：跨仓实测 403「会话 token 无权访问该仓库事件」——
  **403 是权限不是空集**，不得读成「无事件 / 未回执」，直接重锚 + 标降级 + 写明定位窗口：
```bash
grape issues events --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out \
  | jq -r '.events[] | [.seq,.event_type,.agent_type,.created_at,(.is_agent_conclusion|tostring)] | @tsv' | tail -20
```
- **验收 fixture（本段口径的实跑回归）**：`.comments`=140（反馈记录时为 129）/ 窗口 20 / 锚点 `203201599`
  出窗且 < 窗口最小 id `203202071` → 唯一允许动作 = **不判未回执** + `[degraded:comment-window]` +
  重锚或 `issues events` 回溯，并显式**禁止按旧锚点复量**。
- **双寻址（回执登记行必写本次寻址口径）**：`--number` = Issue 编号（页面可见的 #N），
  `--issue_id` = 内部需求卡片 id（`pending-review` / `review-pass` / `review-reject` / `status get` 只收它，
  取 `issues detail` 的 `issue_id`）；混用会把结论落到错误对象上，登记行写明本次用的是哪一种。
  字段定义见 #4744 / #4748 / #4757 既有段，本段不重复定义。
- 上游分页 / 游标 / 按 id 单条读取（`--since-id` / `--page` / `--per_page` / `total` / `has_more`）回链
  grape-dev/grape#2893，本仓只登记不代偿。