# Grape CLI 能力边界与错误排查（QA-CLI 版）

> 本文件承载 **复评增量取证**、**issues 子命令参数口径**、**目标契约登记**、**能力边界与绕行**、**错误排查**与 **L0 锚点新鲜度**；日常命令面与写端 body 契约见 `grape-cli-reference.md`。
>
> **版本来源（version_source）**：以 `$GRAPE_WORK_BRANCH` 为开发基线；注入副本若与本基线不一致，以基线为准重读（`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "skills/qa/code-quality/qa-cli/references/grape-cli-capability-boundary.md" --ref "$GRAPE_WORK_BRANCH" --json-out`）。

## 复评增量取证命令口径（`OLD_HEAD` → `NEW_HEAD`）

> 用途：PR 复评时直接取两 sha 之间 **commit 级行级 diff**（命令来源 = `qa-runbook-analysis.md` Step A2「复评增量核对标准序列」）。**先走主路径，`contents --ref` 双拉只作兜底。**

```bash
# ① 定位增量 commit：--sha 按 ref/tag/commit sha 过滤提交历史（缺省=默认分支），读到 OLD_HEAD 即停 → 区间 (OLD_HEAD, NEW_HEAD]
#    ⚠️ 顶层是裸数组（无 commits 外壳键），元素 {"sha","html_url","commit":{"author","committer","message"}}
#    ⚠️ ref 过滤用 --sha {ref}；--ref 只属于 contents/tree，误用于 commits 报 No such option '--ref'
#    ⚠️ 区间截取的 jq 只在 qa-runbook-analysis.md Step A2 ① 定义一次，本文件不重复登记
grape git-repo commits --owner {owner} --repo {repo} --sha {new_head} --per_page 100 --json-out

# ② 逐 commit 取行级 diff（主路径，git 原生只读透传）：先看规模再读 hunk
grape git show {sha} --stat   # 涉及文件 + 增删行数
grape git show {sha}          # 行级 diff hunk（@@ -a,b +c,d @@；新文件侧 +c 段即 findings 行号）

# ③ 兜底：contents --ref 双拉后本地比对（仅在下方触发条件命中时才执行）
grape git-repo contents --owner {owner} --repo {repo} --path {file} --ref {old_head} --raw
grape git-repo contents --owner {owner} --repo {repo} --path {file} --ref {new_head} --raw
```

- **字段口径**：`commits` / `branches` 的 `--json-out` 顶层均为**裸数组**（无 `commits`/`branches` 外壳键；元素字段见 `grape-cli-reference.md`「仓库信息 / 分支 / 提交」节），取值一律 `.[]`，禁写 `.commits[]` / `.branches[]`（报 `Cannot index array with string`）；`commits` 仅支持 `--per_page`（max 100），无 `--page`。
- **兜底触发条件（命中任一才走 ③，并在证据里注明原因）**：
  1. `grape git show {sha}` 报 `fatal: bad object {sha}` / `unknown revision`（本地非 git 仓库 / 浅克隆缺对象）；
  2. `commits --sha` 上游 404（实测 `HTTP 404 ... "{ref} branch or tag or commit not found"`），或返回列表不含 `OLD_HEAD`（区间 > 100 条 / 旧 head 被强推丢弃）；
  3. `pulls files` 对新增文件返回 `patch.diff` 为空（`diff_unavailable_reason=upstream_missing`，字段路径由 Issue #4104 独立跟踪），需确认该文件当前内容时。
- **不属本节口径**：平台侧 commit/compare 级 diff 端点、`pulls files --since {sha}` 均未上线（grape 仓另轨跟踪）——取证统一按上述主路径 + 兜底，不拼未上线端点。

## issues 子命令参数口径（三套）

`grape issues` 组**不是同一套传参**：照抄兄弟子命令补 `--owner`/`--repo` 会直接报 `No such option '--owner'`（逐命令 `--help` 核对于 0.3.4）。

| 口径 | 子命令 |
|------|--------|
| `--owner` + `--repo`（`detail` / `pipeline` / `events` 另需 `--number`） | `issues list` · `issues detail` · `issues create` · `issues pipeline` · `issues events` |
| **仅 `--issue_id`**（平台内部 id，不是 Issue 编号） | `issues status get` · `issues pending-review` · `issues review-pass` · `issues review-reject` · `issues awaiting-input` · `issues qa-conclusion` · `issues list attachments` |
| **仅 `--repo_key`**（仓库键，无 owner/repo） | `issues mine` |

- **`issues qa-conclusion`**：仅收 `--issue_id`，body 字段 `verdict`（`pass`/`fail`/`clear`）/`pr_number`（整数，无 PR 传 0）/`reason`；A2A handoff 前须先登记（未登记 handoff 报 `qa_verdict_inconclusive`），示例见 `grape-cli-reference.md`。

- **判据**：报 `No such option '--owner'` → 该子命令属口径②，改传 `--issue_id`（补 `--repo` 无用、不要重试）。
- **取内部 id**：优先用注入的 `$GRAPE_ISSUE_ID`；未注入时才 `grape issues detail --owner {owner} --repo {repo} --number {number} --json-out`，返回字段是 **`issue_id`**（不是 `id`），`| jq -r '.issue_id'` 取值。
- **不重复登记**：`issues list attachments` 正文见 #4123 / #4341，审核点回读见 #4374——本文件只固化参数口径。

> **TARGET-CONTRACT-BEGIN** · comments-pagination-anchor-events-window · Issue #5043 · dep-in-transit · flip=落地判据见正文（`--help` 实列 A/B/C 参数 + 平台发布记录）

## 评论读取与事件窗口：目标契约登记（上游 dep-in-transit）

> **状态：登记（target contract），不是当前实列。** 本段登记 Issue #5043 的 A/B/C 目标契约与上游边界口径，作为上游 `grape-cli` 的承接输入。
> **上游未落地前不要按本段拼命令**：读侧仍按上文「常用命令」的实列口径执行，本段参数/子命令一律视为**尚未提供**。
> 落地判据：CLI 版本 > 0.3.4，且 `grape {组} {动词} --help` 的 Options 中实列下列参数/子命令（契约版本以平台发布记录为准，本仓无版本锚点）。

### A/B/C 目标契约

| # | 能力 | 目标命令 | 新增参数 / 出参 | 当前实列（尚未提供） |
|---|------|---------|----------------|--------------------|
| A | 评论分页 | `git-repo issues comments list` | `--page`、`--per_page`（单页上限 ≥100）；出参 `total`、`has_more` | 0.3.3 及以下无分页入参（固定窗口，长度由上游 provider 决定，不写死条数）；0.3.4 起实测支持 `--page`/`--per_page`（上限 100） |
| B | 锚点回读 | `git-repo issues comments get`（0.3.4 起已上线） | `--comment_id`（兼容数字 note_id 与 hex id）；出参为该评论原文 | 0.3.4 起实测支持 get（`--comment_id`）；0.3.3 及以下 comments 组无 get |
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

## 能力边界与绕行（#13373 缺口收敛）

> 30 张成员单的 CLI 能力缺口按「缺口族」收敛于此表；逐单复验见 `skills/issue/feedback-loop/grape-skill-issue/references/cli-gap-verify-matrix.md`。表内替代链路只列 grape 0.3.4 实测可用命令；未实现能力统一写「不可用 + 替代链路」，不写伪命令。

| 缺口族 | 报错原文（可 grep） | 0.3.4 现状 | 替代链路（实测可用） |
|--------|--------------------|-----------|---------------------|
| 1 检索与路径过滤 | `No such option '--path'. Did you mean '--depth'?`；`No such command 'search'`；`HTTP 400: 该平台（gitcode）暂不支持递归树` | `git-repo tree` 仅 `--depth single`；`contents` 只能逐层列举；无全仓内容检索 | `grape git-repo tree --owner {owner} --repo {repo} --depth single --json-out` 定层 → `grape git-repo contents --owner {owner} --repo {repo} --path {dir} --ref {sha} --json-out` 逐层列举 → `grape git-repo contents --owner {owner} --repo {repo} --path {file} --raw` 读单文件；落点以 `--ref {sha}` 锚定；本地已物化仓可用 grep。tree/contents 细则只加指针，见 #12386 |
| 2 分支比对 | `No such command 'diff'`；`No such command 'compare'` | `pulls` 仅 comments/create/files/get/issues/list/merge/update，无 diff/patch/compare；无 ahead/behind | `grape git-repo commits --owner {owner} --repo {repo} --sha {head} --per_page 100 --json-out` 与 `--sha {base}` 两列表做集合差（列表顺序非父序，仅判领先/落后集合）→ `grape git-repo pulls files --owner {owner} --repo {repo} --number {pr} --json-out` 取变更文件集/计数；祖先关系无法机械判定时标 `unobserved(no-compare)`，不臆断 |
| 3 参数位 | `No such option '--timeout'`；`cannot read --json file '...'`；`HTTP 422 ... string_pattern_mismatch`（`--status open`） | `--timeout` 仅根级；`--json` 已支持 `@file` / `--json-file`；`issues list --status` 只收生命周期枚举 | 超时用根级 `grape --timeout {N} {子命令} ...`；长 body 用 `grape git-repo issues update --json-file {path}`（缺文件报 `cannot read --json file`）；`issues list --status` 取 `active`/`processing`/`awaiting_input`/`pending_review`/`completed`/`cancelled`/`failed` 或留空；`git-repo issues list --state open|closed|all` 属另一套，勿混用 |
| 4 组命令裸调用与输出形态 | 裸调用 `grape git-repo pulls` → rc=2 且输出 `Usage:` 帮助文本；`No such option '--per_page'`（labels list） | 裸调用 exit 2、help 落 stdout/stderr；`labels list` 无分页；`--json-out` 遇正文裸控制字符时可能非法 JSON | 必须显式到动词（`grape git-repo pulls list` / `grape git-repo labels list`）；禁止裸调用重定向落盘当 JSON；`labels list` 一次全量；解析 `--json-out` 用 `json.loads(..., strict=False)` 兜底裸控制字符（#9310），不判命令失败 |
| 5 元数据与凭据 | `No such command 'tags'`；`No such command 'releases'. Did you mean: milestones?`；`No such command 'credentials'` | 无 tags/releases/credentials；发布状态只能读包内版本文件；凭据异常看 401 | 发布状态：`grape git-repo commits --per_page 20 --json-out` + `grape git-repo contents --path CHANGES.md --raw` + 包内 `__version__`；里程碑用 `grape git-repo milestones --state all --json-out`；凭据按 `HTTP 401` / `grape tasks current --json-out` 判定，不查 credentials |
| 6 标签数组（同族新增） | `HTTP 422 ... 'labels' must be an array of strings`（传 `"a,b"`） | `--help` 仍写 `labels` 为 string，但 0.3.4 服务端要求 JSON 数组 | `grape git-repo issues update --owner {owner} --repo {repo} --number {n} --json '{"labels":["a","b"]}'`（只传数组）；先 `git-repo issues get` 回填 body 防覆盖；标签不存在/无权限按 400/403 降级说明 |

## 错误排查

| 现象 | 含义 | 处理 |
|------|------|------|
| `HTTP 401: ... re-inject` | token 无效/过期/缺失 | 任务级 token 短命，失效属正常：说明「凭据已失效」，不尝试换 token |
| `HTTP 403: ... 不支持会话 token / use GRAPE_API_TOKEN` | 账户/平台类（D 类）拒绝会话凭据 | 本技能一般不涉及；确需时改用 `GRAPE_API_TOKEN`（`grape_`）或 Web JWT |
| `No such option '--event_id'` | 参数名写错（`events detail` 仅接受 `--seq`，事件台账主键口径） | 改用 `grape events detail --seq {seq}`；参数名错误不代表事件不存在，勿据此误判 404/不可复核 |
| `HTTP 404: 事件未找到`（`events detail --seq`） | seq 不在本后端台账（写错或属其他后端实例）；可读性随会话漂移，**非**「不属于本域」的否证 | 用 `grape issues events`（`--owner`/`--repo`/`--number`）取本域 seq 复核；不得判「不属于本域 / 对方读数错误」（见 `qa-runbook-analysis.md` Step A4） |
| `HTTP 403: 会话 token 无权访问该仓库事件`（`issues events`） | 跨仓权限边界（目标仓不在本会话可见域） | 说明需权限；不判「事件不存在」，不换 token 不绕行 |
| `No such command 'X'. Did you mean: A, B?` | 命令名写错 | 按建议改；或 `grape commands {关键词}` 查 |
| `No such option '--owner'` | 该 `issues` 子命令只收内部 id（口径②：`status get`/`pending-review`/`review-pass`/`review-reject`/`awaiting-input`/`list attachments`） | 改传 `--issue_id`（见「issues 子命令参数口径（三套）」，内部 id 取法同节） |
| `unknown request field(s): ... allowed for ...` | `--json` 字段不在请求体允许集 | 先走降级链 ①：`tools/contract/grape_cli_contract.json` 的 `body_fields` 对允许集；字段级细节才用守卫内探测 `timeout 20 grape {group} {verb} --help`（`exit 124` / 空输出 = 探测不可用 → 降级链 ③ 照抄本文样例，**禁止原样重试**） |
| `HTTP 422 ... body Field required` | 该端点请求体必填，命令未带 `--json`（空 body） | 按降级链 ① 契约快照 `body_fields` 的必填项补 `--json` 请求体（样例见 `qa-runbook.md` Step 6c / Step 7）；不是 token/权限问题，勿换凭据重试 |
| `(path not found; try --path '' to list root)` | `contents` 路径不存在 | 先 `grape git-repo tree` / `--path ""` 看根列表定位 |
| `pulls comments create` 405 | GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，非 PR 状态问题，不要归因为「PR 已合并」） | 降级 `grape git-repo issues comments create` 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；无关联 Issue → 结论写入 tasks complete result_text |
| 403（无权限） | 写操作无权限 | 停止并回复「该操作需要管理员/维护者权限，请在 仓库设置中手动配置后重试」 |

## 临时目录统一片段（L0 判定使用）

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
> 判定前置（版本敏感，先 `timeout 20 ... comments list --help` 探测）：0.3.3 及以下 / 契约 v2.3.0a1 的 `git-repo issues comments list` 只收 `--owner` / `--repo` / `--number` / `--json-out`，
> **无分页 / 无游标 / 无 total 入参**，出参是**对象信封** `{"comments":[…]}`（取值一律 `.comments`，非裸数组，勿按 `.[]`）；窗口条数是**实测量**（实测最近 20 条，非契约常量，不得当保证值 / 上限）；**0.3.4 起实测支持 `--page` / `--per_page`（`--per_page` 上限 100、出参含 `has_more`），支持分页时可先按页定位锚点，不止于首屏**；
> comments 族 0.3.3 及以下无 `get`，0.3.4 起 `git-repo issues comments get --comment_id` 可单条读取；仍读不到时「锚点不在窗口里」有两种完全不同的含义——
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
| `UNKNOWN`（= `UNOBSERVED`） | 锚点 ∉ 窗口 ∧（`.comments` 不可得 ∨ `comments list` 非 0 退出） | 不得给覆盖结论；标 `[degraded:comment-window]`，逐条回读记录行写 `unobserved: {原因}`（两者分层，不写同一行，不引入第三种命名） |

判据优先级：id 单调性优先（窗口内 id 与 `created_at` 实测同序）；锚点带时间戳时用 `created_at` 交叉校验，
二者不一致按 `STALE` 保守处理；不据单一判据下结论。`FULL` 用**严格相等** `$w == $t`——写 `>=` 会把退化值读成全量。

### 判定命令（照抄；窗口条数写实测量，不写常量）

```bash
ANCHOR_ID={派发内容里的 comment id}
ANCHOR_TS={可选：锚点时间戳，无则留空}
TOTAL=$(grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out 2>/dev/null | jq -r '.comments | numbers' 2>/dev/null)
grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out > "$RUN/c.json" 2>/dev/null; LIST_RC=$?
case "$ANCHOR_ID" in ''|*[!0-9]*) ANCHOR_OK=0 ;; *) ANCHOR_OK=1 ;; esac
if [ "$LIST_RC" -ne 0 ] || [ -z "$TOTAL" ] || [ "$ANCHOR_OK" -eq 0 ]; then
  echo "UNKNOWN: 窗口不可观测（list rc=${LIST_RC}，.comments=${TOTAL:-不可得}，锚点=${ANCHOR_ID:-空}）→ 不得给覆盖结论；[degraded:comment-window] / unobserved: comment-window"
else
  jq -r --argjson a "$ANCHOR_ID" --argjson t "$TOTAL" --arg ts "${ANCHOR_TS:-}" '.comments | (length) as $w | ([.[].id]|min) as $minid | (map(.created_at)|min) as $oldest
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