# QA-CLI 执行走查表（runbook）

> **版本来源（version_source）**：以 `$GRAPE_WORK_BRANCH` 为开发基线；注入副本若与本基线不一致，以基线为准重读（`grape git-repo contents --ref`）。

> 目的：把 QA Agent 审查 PR 的**每一步要做什么 + 用哪条确切命令**固化下来，Agent **照着执行、不要查 `--help` / `grape commands`**。
> 环境变量可直接使用：`$ISSUE_NUMBER`、`$PR_NUMBER`、`$REPO_FULL_NAME`（owner/repo，**仓库标识的唯一权威**）、`$GRAPE_SCENE_ID`（当前场景）、`$GRAPE_WORK_BRANCH`（目标分支）、`$GRAPE_SESSION_TOKEN`/`$GRAPE_SERVER_URL`（grape 自动读取）；`$REPO_OWNER`/`$REPO_NAME` **注入可能为空或不是仓库属主**，缺失或与 `$REPO_FULL_NAME` 不自洽时**一律取派生值**（见下方派生片段）。`$ACCOUNT` 只是 webhook 触发人 `actor`，**不是 owner、禁止作 `--owner`**。目标合入分支统一解析为 `$WORK_BRANCH`（Step A1 取 PR base，缺省仓库默认分支）。
> **评论前缀硬规**：评论 body 一律以 `[$AGENT_NAME]`（当前 Agent 名）开头；构造 `--json` body 时用双引号使 `$AGENT_NAME` 展开。
> ⚠️ **仓库标识派生（任何 `git-repo`/`issues` 命令之前先执行）**：本 runbook 各步骤是**独立 shell 块**，派生值必须 `export` 才能带进后续块；`REPO_OWNER`/`REPO_NAME` 缺失或与 `REPO_FULL_NAME` 不自洽时按派生值覆盖并告警（自洽值不覆盖）：
> ```bash
> [[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
> { [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-<空>} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
> { [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-<空>} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
> [ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || { echo "前置检查未通过：REPO_OWNER/REPO_NAME 派生结果为空（REPO_FULL_NAME 形如 owner/ 或 /repo）" >&2; exit 1; }
> echo "owner=$REPO_OWNER repo=$REPO_NAME"   # 派生结果自证：应与 REPO_FULL_NAME 一致
> ```
> ```powershell
> # PowerShell：派生并写入进程环境作用域（后续命令生效）
> if ($env:REPO_FULL_NAME -notmatch '/') {
>   Write-Error "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 '/'）"; exit 1
> } else {
>   $p = $env:REPO_FULL_NAME -split '/', 2
>   if (-not $env:REPO_OWNER -or $env:REPO_OWNER -ne $p[0]) { Write-Warning "REPO_OWNER 派生覆盖 → $($p[0])"; $env:REPO_OWNER = $p[0] }
>   if (-not $env:REPO_NAME -or $env:REPO_NAME -ne $p[1]) { Write-Warning "REPO_NAME 派生覆盖 → $($p[1])"; $env:REPO_NAME = $p[1] }
> }
> ```
> 后续步骤可直接照抄 `--owner "$REPO_OWNER" --repo "$REPO_NAME"`（均取派生值）；若在新开的 shell 会话中执行，先重跑本片段再继续。

---

## 分析（每次执行先分析，必须按 0→1→2→3 顺序；上一步未完成不得进入下一步）

### Step A0 · A2A 触发识别
- 事件为 `a2a_event` → 从 prompt「A2A 目标 PR：#N」/前序摘要提取 `$PR_NUMBER`；跳过 Step A1（PR 配置检查）；变更以首次审查处理。
- `pull_request_opened` → 执行 Step A1 配置检查。
- `pull_request_updated` / `push` / `note_hook_pr` → 跳过配置检查（已在创建时查过）。

- **`issue_comment` 事件轮 · PR 编号解析（判据 A 的前置解析细节，只做一次）**：本段只补「PR 编号怎么拿到」；A/B 分派判据与判据 B 收尾模板见同段 `issue_comment` 入口分派，不重复定义（若当前基线版本尚无该节：命中即从 Step A2 起复审，未命中即只回复 Issue 并按 Step 7 收尾）。
  - ⚠️ **空值前置判断（硬约束）**：`issue_comment` 下 `$PR_NUMBER` **可能未注入（空值）**。**空值禁止直接调用** `grape git-repo pulls get --number "$PR_NUMBER"`——空值请求返回 `HTTP 404`，与本仓库「PR 不存在」的 404 属同类响应，文案里没有「编号为空」的信息（Issue #249 的 `qa:issue_comment` 复核轮实测两者同文案，Agent 只能自行从评论文本推断出 PR 编号才走通）；**不得用空值调用探测 PR 是否存在**，必须先判空再取编号。
    ```bash
    echo "PR_NUMBER=${PR_NUMBER:-<空>}"   # 仅回显是否为空；为空 → 走下方提取链，不得直接 pulls get
    ```
  - **PR 编号四级提取链（按优先级，命中即停，判据机械可判）**：

    | 级别 | 来源 | 判定 | 结果 |
    |------|------|------|------|
    | ① | 注入值 `$PR_NUMBER` | 非空 → 直接用，不再解析 | 命中 → 跳过 Step A1，从 Step A2 起复审 |
    | ② | prompt「A2A 目标 PR：#N」/ 前序 Agent 摘要 | 与 `a2a_event` 分支同口径 | 同上 |
    | ③ | Issue 评论文本「PR #N」「复核 PR #N」「PR [#N](链接)」 | 最新评论命中 + `pulls get` 校验 `state=open` | 同上 |
    | ④ | `pulls list --state open` 关联匹配兜底 | 按 Issue 关联（body / title / `feat/issue-N`）**唯一命中** | 同上 |
    | — | 四级全未命中 / ③ 命中但非 `open` / ④ 多命中 | — | **无 PR → 判据 B（纯 Issue 评论入口）** |

    ```bash
    # ① 注入值
    PR_CANDIDATE="${PR_NUMBER:-}"

    # ② prompt / 前序摘要（PROMPT_TEXT = 本次事件 prompt 原文，与 a2a_event 分支同口径）
    #    PR_CANDIDATE="$(printf '%s' "$PROMPT_TEXT" | grep -oE 'A2A 目标 PR[^0-9]{0,4}#?[0-9]+' | sed -n 's/.*[^0-9]\([0-9][0-9]*\)$/\1/p' | head -1)"

    # ③ Issue 评论文本（最新评论优先；兼容「PR #N」「复核 PR #N」「PR [#N](url)」）
    if [ -z "$PR_CANDIDATE" ]; then
      PR_CANDIDATE="$(grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out \
        | jq -r 'sort_by(.created_at) | reverse | map(.body // "") | join("\n")' \
        | grep -oE 'PR[[:space:]]*\[?#[0-9]+' | grep -oE '[0-9]+' | head -1)"
      # 校验：编号须真实存在且仍为 open（已合入/关闭的 PR 无复审语义，候选作废并继续 ④）
      if [ -n "$PR_CANDIDATE" ]; then
        STATE="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_CANDIDATE" --json-out 2>/dev/null | jq -r '.state // empty')"
        [ "$STATE" = "open" ] || { echo "③ 候选 PR #$PR_CANDIDATE state=${STATE:-未知} → 作废，继续 ④"; PR_CANDIDATE=""; }
      fi
    fi

    # ④ pulls list 关联匹配兜底（唯一命中才采用；多命中 → 无法确定，按判据 B 处理）
    if [ -z "$PR_CANDIDATE" ]; then
      PR_CANDIDATES="$(grape git-repo pulls list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state open --per_page 100 --json-out \
        | jq -r --arg n "$ISSUE_NUMBER" '.[] | select( (((.body // "") + " " + (.title // "") + " " + (.source_branch // "")) | test("#" + $n + "([^0-9]|$)|issue-" + $n + "([^0-9]|$)")) ) | .number' | sort -u | tr '\n' ' ')"
      CNT="$(printf '%s' "$PR_CANDIDATES" | wc -w)"
      if [ "$CNT" -eq 1 ]; then PR_CANDIDATE="$PR_CANDIDATES"; fi
      echo "④ 关联命中：${PR_CANDIDATES:-<无>}（cnt=$CNT）→ 采用 ${PR_CANDIDATE:-<无>}"
    fi

    # 定稿：解析到编号才写入 $PR_NUMBER（后续 Step A2 起统一使用该编号）
    if [ -n "$PR_CANDIDATE" ]; then
      PR_NUMBER="$PR_CANDIDATE"; echo "PR_NUMBER=$PR_NUMBER（来源：①注入/②prompt/③评论/④关联）"
    else
      echo "未解析到 PR 编号 → 判据 B（纯 Issue 评论入口）"
    fi
    ```

  - **命中（`$PR_NUMBER` 解析后非空）→ 从 Step A2 起复审**：跳过 Step A1（PR 配置检查），变更按首次审查处理——与判据 A 口径一致。若 `pulls get` 返回 404，提示写「PR #N 不存在或不可见」，与「未解析到 PR 编号」**分开表述**。
  - **未命中（四级全未命中）→ 衔接判据 B（纯 Issue 评论入口）收尾**：只回复 Issue + `tasks complete`（不置审核点、不发起 A2A）；提示文案固定为「未从本次评论 / prompt 解析到可关联的 PR 编号（判据 A 未命中），本次仅做 Issue 答复」，**不得**写成「PR 不存在」——后者只在拿到具体编号且 `pulls get` 返回 404 时使用。

- ⚠️ **工作区无目标仓库 worktree**（只剩 `.skills/`/`.project-info/` 注入目录，或会话 git 只读 `GRAPE_GIT_WRITABLE=false`）→ 进入 Step A1 前先过判定门 `git -C <WS> rev-parse --is-inside-work-tree`（+ `--show-toplevel` 防外层父仓库假 present），命中 `absent` 按 `references/worktree-absent-fallback.md` 路径 A 物化 `pulls get` 的 `head.sha` 后单次前台复跑门禁；物化失败转路径 B 静态取证并标 `unobserved(环境不满足: materialize-failed)`；**不得**因「工作区没有代码」判通过或跳过。

### Step A1 · PR 配置检查（仅首次 `pull_request_opened`）
```bash
# 0) 先派生仓库标识（文首片段）：以下 --owner/--repo 一律取派生值，禁止用 $ACCOUNT
[[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
{ [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-<空>} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
{ [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-<空>} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
[ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || { echo "前置检查未通过：REPO_OWNER/REPO_NAME 派生结果为空（REPO_FULL_NAME 形如 owner/ 或 /repo）" >&2; exit 1; }
echo "owner=$REPO_OWNER repo=$REPO_NAME"   # 派生结果自证：应与 REPO_FULL_NAME 一致
[ -n "${PR_NUMBER:-}" ] || { echo "前置检查未通过：PR_NUMBER 缺失" >&2; exit 1; }
# 1) 取 PR 详情；同时解析目标合入分支（PR 的 base）供 Step 4 工作流审查核对基准
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out   # 取 head.sha / base.ref
WORK_BRANCH="${GRAPE_WORK_BRANCH:-$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | jq -r '.base.ref // "main"')}"
echo "work_branch=$WORK_BRANCH"   # 缺省仓库默认分支，不要写死 main
# 需求卡片内部 id（pending-review / review-pass / review-reject 的 --issue_id 用，非 issue 编号）
# ⚠️ 口径：status get / pending-review / review-pass / review-reject / awaiting-input 仅收 --issue_id，不接受 --owner/--repo（口径表见 references/grape-cli-reference.md「issues 子命令参数口径（三套）」）
# ⚠️ 优先用已注入的环境变量 $GRAPE_ISSUE_ID；未注入时才降级用 issues detail 解析（兜底）
# ⚠️ PR 订阅场景（PR 无关联 Issue）：$GRAPE_ISSUE_ID / $ISSUE_NUMBER 均不注入，审核点载体改用 $PR_NUMBER（非 CLI 可用 $GRAPE_PR_TICKET_ID，伪 id 形如 pr_N_scene，API 亦可传 #pr_ 形式），不要传空 $ISSUE_ID（400 invalid issue_id）
# issues detail 返回顶层 issue_id（旧版可能仅 id），故用 .issue_id // .id 双兜底；解析为空 → 不得把空值传给 --issue_id，不得用 ISSUE_NUMBER 编号兜底（issue 编号 ≠ 内部 id）
ISSUE_ID="${GRAPE_ISSUE_ID:-$(grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | jq -r '.issue_id // .id' 2>/dev/null)}"
# 审核点载体按 $GRAPE_PR_TICKET_ID 是否存在分派：PR 无关联 Issue → $PR_NUMBER（CLI 0.3.4 收纯数字）；
# 真实 Issue → 已解析的 $ISSUE_ID，勿回落 $PR_NUMBER（GRAPE_ISSUE_ID 解析失败时会误打 PR 票据）
if [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
  REVIEW_ISSUE_ID="$PR_NUMBER"
else
  REVIEW_ISSUE_ID="$ISSUE_ID"
fi
echo "issue_id=$ISSUE_ID review_issue_id=$REVIEW_ISSUE_ID"   # 解析为空 → 说明无法确定 issue_id，与 issue 编号不混用
```
- ⚠️ **`$GRAPE_WORK_BRANCH` 语义（重要，避免误判）**：它是**整个仓库/场景的开发基线分支**，可能叫长期分支（`dev`/`weekly-xx`）**或 `feat/issue-N`（N 不一定等于当前 Issue/PR 编号，是场景配置的基线名）**——不是"当前 Issue 的专属分支"。
  - **默认采用 `$GRAPE_WORK_BRANCH` 作为 PR 审查的基准确认**；若该变量未注入，则以 PR 的 `base.ref`（>= 仓库默认分支）为 `$WORK_BRANCH`。
  - 即使它叫别的 Issue 分支名，也不要因名字含其它 Issue 号就丢弃/改写为 main；仅当 PR 的 `base.ref` 明确指向其它分支（stacked PR 依赖）时以 PR base 为准。
  - 优先级：`$GRAPE_WORK_BRANCH`（权威）> PR `base.ref` > 仓库默认分支 > `main` 探测。
- 按 `references/pr-config-check.md` 检查，不通过项记录到 `review_comments`（暂不评论）。
- 有关联 Issue → `grape git-repo issues comments create ... --json '{"body":"[$AGENT_NAME] 📌 关联 PR #'"$PR_NUMBER"'"}'`；对应 Issue 是 bug → 更新标签 `bug,triaged`。

### Step A2 · 变更检视
```bash
cat ../.last_pr_review/{$PR_NUMBER}.sha 2>/dev/null   # 本机标记文件（上一轮审查的 head SHA）
```
- 不存在 → **首审**：无前序 head，后续能力项按 PR 全量 diff（`pulls files`）审查，进入 Step 1 等能力项。
- SHA 不同 → **复评（增量核对）**：先执行下方「复评增量核对标准序列」取得 `OLD_HEAD → NEW_HEAD` 的 commit 级行级 diff，再进入 Step 1 等能力项。
- SHA 相同 → 无新变更，跳过以下所有能力项（配置检查评论仍发送），进入 Step 6 收尾。
- **本轮收尾时统一用本轮 `head.sha` 覆盖标记文件**（首审与复评同一动作），供下一轮增量核对：`mkdir -p ../.last_pr_review && echo "$NEW_HEAD" > ../.last_pr_review/{$PR_NUMBER}.sha`。

#### 复评增量核对标准序列（`OLD_HEAD` ≠ `NEW_HEAD` 时必做）
> 目标：直接取得 `OLD_HEAD → NEW_HEAD` 区间的 **commit 级行级 diff**。**默认不做** `contents --ref` 全量双拉（大文件如 872 行文档既慢又易漏审），双拉只在下方触发条件命中时作兜底。

```bash
# 0) 定边界：旧 head 取标记文件，新 head 取 PR 详情
OLD_HEAD="$(cat ../.last_pr_review/{$PR_NUMBER}.sha 2>/dev/null)"
NEW_HEAD="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | jq -r '.head.sha')"
echo "old=${OLD_HEAD:-<无,按首审处理>} new=$NEW_HEAD"

# ① 定位增量 commit：按 NEW_HEAD 取提交历史，截取 (OLD_HEAD, NEW_HEAD] 区间（读到 OLD_HEAD 即停，不含 OLD_HEAD）
#    ⚠️ commits --json-out 顶层是裸数组（无 commits 外壳键）；OLD_HEAD 未命中 → 区间超 100 条或对象缺失，走 ③
grape git-repo commits --owner "$REPO_OWNER" --repo "$REPO_NAME" --sha "$NEW_HEAD" --per_page 100 --json-out \
  | jq -r --arg old "$OLD_HEAD" '
      [ .[] | {sha, msg: (.commit.message | split("\n")[0])} ]
      | (map(.sha) | index($old)) as $i
      | if $i == null then "OLD_HEAD 未命中（区间>100 条或对象缺失）→ 按 ③ 兜底" else .[0:$i] end
      | if type == "array" then (.[] | "\(.sha) \(.msg)") else . end'
#    → 增量 commit 列表（sha + 首行 message，最新在前）= 本轮审查范围

# ② 逐 commit 取行级 diff（主路径：git 原生只读透传，不进全量 contents 双拉）
grape git show {sha} --stat   # 该 commit 涉及文件 + 增删行数（核对文件清单）
grape git show {sha}          # 行级 diff hunk（@@ -a,b +c,d @@ 给新旧行号，直接对齐 findings 的 文件路径:行号）

# ③ 兜底（仅下方触发条件命中才执行）：contents --ref 双拉 → 本地比对
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path {file} --ref "$OLD_HEAD" --raw
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path {file} --ref "$NEW_HEAD" --raw

# ④ 行号核对：以 ② 的 hunk 行号（新文件侧 +c 段）与文件行数为准
```

- **主路径优先级（按序，不要倒过来）**：`commits --sha` 框定增量区间 → `git show {sha} --stat` 看规模 → `git show {sha}` 读 hunk → hunk 行号 + 文件行数核对。
- **兜底触发条件（命中任一才走 ③，并在证据中注明原因与命中项）**：
  1. 本地工作区非 git 仓库 / 浅克隆（shallow）缺对象 → `grape git show {sha}` 报 `fatal: bad object {sha}` / `unknown revision`；
  2. `commits --sha` 上游 404（实测：`HTTP 404 ... "<ref> branch or tag or commit not found"`），或返回列表不含 `OLD_HEAD`（区间 > 100 条 / 旧 head 已被强推丢弃）；
  3. `pulls files` 对新增文件返回 `patch.diff` 为空（`diff_unavailable_reason=upstream_missing`，字段路径由 Issue #4104 独立跟踪），需确认该文件当前内容时。
- **取证结论去向**：增量 commit 列表、涉及文件、hunk 行号、取证方式（`git show` 主路径 / `contents --ref` 双拉 + 原因）一并写入 Step 6「变更增量核对（复评）」条目，**不得留空**；findings 行号以本轮增量 diff 为准。

### Step A3 · 任务类型判断
| 判断条件 | 任务类型（按顺序执行） |
|---------|----------------------|
| 纯文档变更（改动文件后缀全部 ∈ {.md, .mdx} 等文档类，无代码与无 IaC） | 常规审查（五轴按 Step 1 文档口径）→ 工作流审查 → A2A → 评论；**跳过 Step 2 / Step 3** |
| PR 修改 `skills/` 下的非纯文档（代码/配置）文件 | 常规审查 → Skill 审查 → 工作流审查 → A2A → 评论 |
| PR 含 IaC（K8s/Terraform/Dockerfile） | 常规审查 → IaC 审查 → 工作流审查 → A2A → 评论 |
| 普通代码变更 | 常规审查 → 工作流审查 → A2A → 评论 |
| 无新变更 | 不做处理，进入 Step 6 收尾 |

- ⚠️ **纯文档行置表首（判定顺序即表序）**：仅改 `skills/**/*.md` 的 PR 命中「纯文档变更」行而非 `skills/` 行；出现任一非文档后缀（混合 PR）即不命中纯文档行，落回下三行。文档口径五轴只在 Step 1 子块定义一次，本表仅引用。

---

## 执行（能力项）

### Step 1 · 常规审查（5 轴：正确性/可读性/架构/安全/性能）
```bash
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out   # 既有行内评论（响应 id 与 note_id 同值，供 update/delete 的 --comment_id 使用）
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out           # 变更文件 + diff（出参为 {_pagination, files} 信封，取值见下方「pulls files 出参口径」）
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out             # PR 详情（head.sha）
```
- **`pulls files` 出参口径（对象信封，勿按平铺数组取数；字段全集与样例见 `references/grape-cli-reference.md`）**：
  `--json-out` 顶层是 `{"_pagination":{...},"files":[...]}`，`files[]` 是变更文件数组（十三键：filename / additions / deletions / sha / patch / diff …），
  逐行 diff 在 `.files[].patch.diff`（`patch` 是对象；`files[].diff` 是整段 diff 字符串）。
  ```bash
  # 出参 = {_pagination, files[]}；信封态取值照抄下面四行
  F() { grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; }
  F | jq -r '.files[].filename'                                            # 文件名清单
  F | jq '[ .files[] | .additions ] | add'                                 # 新增行加总（删除行换 .deletions）
  F | jq -r 'if type=="array" then .[] else .files[] end | .filename'      # 两态兼容（0.3.3 裸数组 / 0.3.4+ 信封）
  ```
  - ❌ `.[] | .filename`：信封态 `.[]` 只展开出 `_pagination`（对象）与 `files`（数组）两个 value，报 `Cannot index array with string "filename"`。
  - ❌ 裸数组态直接 `.files[]`：报 `Cannot index array with string "files"`。
  - ❌ `(.files // .)[]` **不是**两态通用写法：`//` 只兜 null/false、不兜 error，裸数组态实测 rc=5。加总也别写流式 `.files[].additions | add`（流式输入 `add` 报错），用数组包裹再 `add`。
  - 无 jq 等价（python3）：`F | python3 -c 'import json,sys; d=json.load(sys.stdin); fs=d if isinstance(d,list) else d.get("files",[]); print(sum(x.get("additions",0) for x in fs))'`。
  - 实测最小样例（grape 0.3.4 / 契约 v2.3.0a1）：`{"_pagination":{"page":1,"per_page":100,"total_pages":1,"changed_files":3,"has_more":false},"files":[{"filename":"skills/qa/.../SKILL.md","additions":1,"deletions":1,"patch":{"diff":"@@ -1,4 +1,4 @@"}}]}`。
- 对每条既有评论：若问题已修复 → 用 `pulls comments update` 改写为「已修复」结论（契约已支持该命令，勿再假设不存在）。
  - **端点与参数口径**：`PATCH /api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}`；`--comment_id` 用 `comments create` / `comments list` 返回的数字 `note_id`（list 响应中 `id` 与 `note_id` 同值；hex id 也兼容，服务端自动映射回 note_id）；`body` 必填。
  - **update 样例**（body 先落文件 → `--json @<file>` → `--json-out`，长文本免转义）：
    ```bash
    BODY_FILE="$(mktemp -t pr_comment_body.XXXXXX.json)"
    cat > "$BODY_FILE" <<JSON
    {"body":"[$AGENT_NAME] ✅ 已修复：原问题已按当前代码修正"}
    JSON
    grape git-repo pulls comments update --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
      --comment_id "<note_id>" --json @"$BODY_FILE" --json-out
    ```
  - **判定链（必须回读比对，不凭返回值/空体判定成功）**：
    1. update 后执行 `grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out`，回读该评论 `body` 与目标 body 比对；**一致 = 成功**。
    2. 返回 `{}` 或回读 `body` 与目标不一致 = **未落地**（⚠️ **update 返回 `{}` 不得视为成功**）→ 走兜底：`pulls comments delete` 删除该条 → `pulls comments create` 重新发布（复用同一份 body 文件，`[$AGENT_NAME]` 前缀只拼一次，避免重复前缀）：
       ```bash
       grape git-repo pulls comments delete --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --comment_id "<note_id>" --json-out
       grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json @"$BODY_FILE" --json-out
       ```
    3. **兜底 delete 仅允许作用于本 Agent 自己以 `[$AGENT_NAME]` 开头的评论**：删除前先 `comments list` 校验目标评论 body 前缀，前缀不符或无前缀（他人评论）一律不删，改为在汇总评论说明"已在当前 PR 修复"。
- 新问题 → 评论（⚠️ 契约仅支持 `body` 字段，**不支持** `commit_id`/`path`/`position` 行内定位字段，传入会报 `unknown request field(s)`）：
  ```bash
  grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
    --json '{"body":"[$AGENT_NAME] 🔴 Critical(src/config.py:42)：硬编码密钥，建议使用环境变量"}'
  ```
  - 行内定位暂不支持：问题位置以 `文件路径:行号` 前缀写进 body（如 `src/config.py:42`）。
- 记录 Critical/Required 问题摘要供 A2A。
- **评论取窗判据（`issues comments list` 固定窗口，实测最近 20 条，无分页）**：取窗照抄 `N={issue_number}; O="${REPO_FULL_NAME%%/*}"; R="${REPO_FULL_NAME#*/}"` 后 `grape git-repo issues get --owner "$O" --repo "$R" --number "$N" --json-out > /tmp/i.json`；`grape git-repo issues comments list --owner "$O" --repo "$R" --number "$N" --json-out > /tmp/c.json`；`python3 -c "import json;t=json.load(open('/tmp/i.json')).get('comments',0);c=json.load(open('/tmp/c.json'));print('total=%s len=%s diff=%s truncated=%s'%(t,len(c),t-len(c),t>len(c)))"` → 判定式 `truncated = .comments > len(list)`；实测（检索时点 2026-12-01）grape-skills#5086 `total=8 len=8 diff=0 truncated=False`、grape-skills#5051 `total=11 len=11 truncated=False`、grape-skills#236 `total=168 len=20 diff=148 truncated=True`（超窗截断正例）。样本随评论增长漂移，只作判据演示，不作常量。
- **锚点回读三步（链式应答引旧 comment id 时必做）**：① 取窗并记窗口边界（最旧/最新 comment 的 `id` 与 `created_at`，即上下界）；② 窗口内按 `id` 命中检索——命中 = 可逐字引用；未命中 = **不得**判「不存在」；③ 未命中一律落模板 `unobserved: comment_id={id}（窗口外；最近窗口 {old_id}..{new_id}；检索时点 {ts}；依据：comments list 无分页/无 get）`。
- **两种结论的处置**：`truncated=False` → 窗口即全量，可作完整性依据；`truncated=True` → 窗口外 comment id 的结论行统一标 `[degraded:comment-window]`、逐条回读记录行写 `unobserved: comment_id={id}`（两层分写，不写同一行，不引入第三种命名），唯一替代取证 = 评论正文自述锚点回读 + `issues get` 时间线交叉核对 + 多次取窗按时间切片自比对 + 人工/跨仓出口；**禁止**以邻近序号、正文引用或缺席反推「不存在」；无可信实测时结论行同样标 `[degraded:comment-window]`（写成 unobserved 的只是逐条回读记录行，不是结论行）。
- **两态与发布判据**：`rc=2` + usage 文本（`No such option`）= 参数不存在（不得记「无评论」）；`rc=0` + 可解析 `[]` = 窗口内确无评论（才可记「无评论」）。发布成功唯一判据 = `comments create --json-out` 返回的评论 id（去重先按 id 命中判定再判重放）；**不得**以窗口内回读自证（超窗必然假阴性）。`pulls comments list` 同为无分页入参，但 `pulls get` 无评论计数字段、无法复算截断 → 结论行标 `[degraded:comment-window]` 保守处理，不得据窗口内缺注记判「未评论」。

- **文档类五轴口径（仅当 Step A3 判为「纯文档变更」时适用；Step A3 仅引用本块，勿在别处平行定义）**：
  - 正确性 = 事实/术语/引用与当前契约一致（命令名、字段名、行号引用），链接与锚点可达；
  - 可读性 = 结构层级、段落长度、表格与代码块规范、中英混排与标点；
  - 架构 = 与既有设计文档/reference 的边界（不重复、不冲突），落点是否符合 skill 目录约定；
  - 安全 = 不泄露凭据/token/内网地址，示例命令不含真实密钥；
  - 性能 = **不适用（文档类）**；若要写性能结论必须有出处，否则标注 `unobserved`。
  - 可选检查提示（不作阻塞项）：markdown lint（如 `markdownlint` / `npx markdownlint-cli2 "**/*.md"`）与锚点/内部链接可达性检查；**工具未安装 → 显式标注「未观察（unobserved）」，不作为阻塞项、不因此判不通过**（与 Step 4 证据口径一致）。

### Step 2 · Skill 审查（仅 PR 改 `skills/` 下的代码/配置类文件；纯文档变更不触发）
按 `references/skill-review-and-quality.md` 审查格式规范/完整性/引用路径/兼容性，发现问题按 Step 1 格式评论（定位以 文件路径:行号 写进 body）。

### Step 3 · IaC 审查（仅 PR 含 IaC 文件；纯文档变更不触发）
按表扫描：K8s（特权容器/hostPath/securityContext/runAsRoot）、Terraform（开放 bucket/ingress 0.0.0.0/0/硬编码凭据）、Dockerfile（FROM latest/ADD/root）、Helm（敏感默认/RBAC/拉取策略）。发现问题按 Step 1 格式评论。

### Step 4 · 工作流审查（Agent Work Loop 五维：任务理解/受控执行/变更验证/可靠交付/经验沉淀）
```bash
grape git-repo tree --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$WORK_BRANCH" --depth single --json-out                          # 目录树（无基线降级时；$WORK_BRANCH 见 Step A1）
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path AGENTS.md --raw                                # 任务理解/受控执行
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path spec --raw                                      # 任务理解
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path tests --raw                                    # 变更验证
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path .github/workflows --json-out                   # CI 门禁
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out                     # 审查/合并记录
# CI 状态取证：先探测通道是否上线，不得静默跳过（0.3.4 实测无 pulls checks 子命令，grape-dev/grape#3329 待上线；无独立 commit status 通道，不输出 absent 假象）
HEAD_SHA="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | jq -r '.head.sha // empty')"
CI_CHECKS="$(grape commands git-repo | grep -cE '^git-repo pulls checks( |$)' || true)"   # 0=未上线
echo "ci_channel: checks=$CI_CHECKS"
if [ -z "$HEAD_SHA" ]; then echo "CI_CHANNEL_CHECKS=absent"   # head.sha 空 → 不探测，走降级②（原因码 empty）
elif [ "$CI_CHECKS" -gt 0 ]; then grape git-repo pulls checks list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out; else echo "CI_CHANNEL_CHECKS=absent（grape-dev/grape#3329 通道待上线）"; fi
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
# ↑ 同为信封 {_pagination, files}，取值与两态写法见 Step 1「pulls files 出参口径」；勿按平铺数组取 .filename
```
- 证据来源标注 **observed / unobserved**；未观察显式标注、不得推断/评分。
- ⚠️ **CI 取证硬口径**：必须先探测通道（`pulls checks`）不得静默跳过；未取证不得自造「未确认/未运行」措辞，统一写 `CI 门禁 unobserved（原因：<code>）`；PR 评论/commit message 的 CI 结论仅作参考性证据，不得升级为 observed、不得据此判「CI 通过」。
- CI 三级降级：① 参考性证据（`pulls comments list` + `commits --sha "$HEAD_SHA"` 取 `.[0].commit.message`，标注来源与时间）；② 仍无 → unobserved + 已尝试命令 + 原因码闭集 `no_such_subcommand`/`404`/`403`/`empty`；③ 红线：不得把通道失败写成 CI 通过、不得编造，unobserved ≠「没有 CI」。
- 发现按 `references/findings-format.md` 契约记录（维度/证据/严重度/影响/修复/验收）。

### Step 4b · 复跑命令核对（claim 复跑前置）
> 复跑脚本与路径（`scripts/foreign_table_refs.py`、`configs/table_ownership.json`、`docs/weekly-11/foreign-refs-allowlist.csv`）位于**受检仓库**，须在其工作目录执行；本仓不含这些文件，不要在本仓照抄。
> PR 自述/历史报告里的复跑命令是 **claim**，不是已执行证据：先与脚本 `--help` 核对，再写入/执行。

**规则**
1. **先核对再执行**：自述/清单里的复跑命令，执行前先 `python3 <script> --help` 核对子命令与**必填参数**；`--check` 不是独立命令，必须同时给出归属来源。
2. **`--owner-json` 与 `--owner` 为互斥必填组**（二选一）：离线/CI 口径**必须**用 `--owner-json configs/table_ownership.json`；`--owner` 是 TSV 解析器（`schema<TAB>table`），喂 JSON 会解析出空归属 → **假绿灯**。
3. **首跑/基线缺失先确认 `--baseline` 路径存在**（如 `docs/weekly-11/foreign-refs-allowlist.csv`）；基线不存在时先盘点生成，再跑棘轮守卫。
4. **脚本/路径 404 或参数报错**（如 `one of the arguments --owner --owner-json is required`）→ 记 `unobserved`，不得按自述判「已复跑通过」。

**完整命令（受检仓库根目录执行，可照抄）**
```bash
# ① 盘点：输出归属矩阵（离线口径，--owner-json）
python3 scripts/foreign_table_refs.py --owner-json configs/table_ownership.json --out /tmp/matrix.csv

# ② 棘轮守卫：与基线比对，新增外部表引用即失败
python3 scripts/foreign_table_refs.py --owner-json configs/table_ownership.json --baseline docs/weekly-11/foreign-refs-allowlist.csv --check
```
- 常见错误：只写 `--check` 而不带 `--owner-json`/`--owner` → 缺必填参数直接报错；`--owner-json` 传 TSV、或 `--owner` 传 JSON → 解析出空归属，命令"通过"但实际未验证任何归属（假绿灯）。

### Step 5 · A2A 通知 coding（有 Critical/Required 问题需修改时）
> ⚠️ 交办前先取当前场景 nodes 并校验含 `coding` 节点，命中才交办；场景未注入且默认链路含 coding → 用默认 `coding`。
```bash
echo "scene_id=${GRAPE_SCENE_ID:+set}"
# 场景 ID 非空时：取场景 nodes → 解析可用 Agent → 校验 coding 命中
SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out 2>/dev/null)"
echo "scene_agents: $(echo "$SCENE_NODES" | jq -r '[.nodes[]?.tag // .nodes[]?.skill] | unique | join(",")' 2>/dev/null)"
if echo "$SCENE_NODES" | jq -e --arg a "coding" '[.nodes[] | ((.tag // "")|ascii_downcase) + " " + ((.skill // "")|ascii_downcase)] | any(startswith($a) or startswith($a + "-"))' >/dev/null 2>&1; then
  echo "OK: scene contains coding node → 可 A2A coding"
else
  echo "BLOCK: scene (id=$GRAPE_SCENE_ID) 不含 coding 节点 → 不发起 coding A2A"
fi
```
- **命中 coding 节点 / 场景未注入** → 发起 A2A：
```bash
grape a2a handoff --json '{
  "agent": "coding",
  "payload": {
    "repository": "'"$REPO_FULL_NAME"'",
    "account": "'"$ACCOUNT"'",
    "issue_number": '"$ISSUE_NUMBER"',
    "pr_number": '"$PR_NUMBER"',
    "context": "PR #'"$PR_NUMBER"' 审查发现问题需要修改：'$REVIEW_SUMMARY'"
  }
}' --json-out
```
- ⚠️ `issue_number` 必填，`pr_number` 填 PR 编号，禁止混用；无法确定 issue_number 则不调 A2A，在评论说明。
- **A2A 编号核验（handoff 成功后）**：`grape a2a status --repository "$REPO_FULL_NAME" --issue_number "$ISSUE_NUMBER" --json-out` 取 `found`/`events[].seq` → `grape events detail --seq {seq} --json-out` 复核事件详情。⚠️ `events detail` **仅接受 `--seq`**（事件台账主键口径），无 `--event_id` 参数——报 `No such option '--event_id'` 是参数名写错，**不代表事件不存在**，不得据此误判 404/不可复核。
- **场景无 `coding` 节点（BLOCK）** → **不发起 coding A2A**：汇总评论措辞温和面向用户，说明"审查已完成，但由于当前开发流水线未配置 **coding Agent**，本次未发起修改 A2A；待你确认/配置该环节后，再进行下一步动作"；`next_step` 用 `reply_comment`。**禁止用"平台返回 skipped / not_in_scene / 请人工确认节点可用性"这类疑似 bug 的硬措辞，也不要暴露 scene id / 场景内部节点信息给用户。**

### Step 6 · 评论回复（⚠️ 所有能力项执行完毕最后统一发，不得中间单独发）
```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json '{"body":"[$AGENT_NAME] 审查报告\n\n## 配置检查\n- ✅ Title：通过\n...\n## 代码审查\n✅ 通过\n\n## 工作流审查\n⚠️ 2 项发现（见下）\n\n## 安全扫描\n✅ 安全\n\n## 合并检查\n⚠️ CI 门禁 unobserved（原因：no_such_subcommand；已尝试：git-repo pulls checks 探测 + commits --sha）"}' --json-out
```
- body 以 `[$AGENT_NAME]` 开头；按「输出规范」逐节组织；全部通过则评论「审查通过，所有检查项均正常」。
- **发帖后复核（必做；`comments list` 无分页，禁用分页参数）**：`pulls comments list` / `issues comments list` **均无 `--page`/`--per_page`**（grape 0.3.4 / 契约 v2.3.0a1；默认仅第 1 页、约 20 条，出参为数组、无 `_pagination`）。发布与复核按 ①②③ 一次完成，**禁止**传 `--page`/`--per_page`（报 `No such option` 属参数不存在，不得据此判发布失败、不得重试）；同一序列对 Step 1 的新问题评论发布同样适用：
  ```bash
  # --- 临时目录统一片段（仓库根 references/temp-dir-snippet.md）---
  TMP="${TASK_TMPDIR:-${SESSION_DIR:-}}"
  [ -n "$TMP" ] || TMP="$(mktemp -d)" || exit 1
  mkdir -p "$TMP" 2>/dev/null || TMP="$(mktemp -d)" || exit 1
  if ! ( : > "$TMP/.grape-write-probe.$$" ) 2>/dev/null; then
    TMP="$(mktemp -d)" || exit 1
  fi
  rm -f "$TMP/.grape-write-probe.$$" 2>/dev/null
  RUN="$(mktemp -d "$TMP/run.XXXXXX")" || exit 1
  # --- 片段结束：后续临时文件一律写 "$RUN/..."（禁止写死 /tmp 或固定文件名）---
  # ① 发布并落凭证：成功判据 = 2xx 且 --json-out 响应 id 非空
  grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
    --json '{"body":"[$AGENT_NAME] ..."}' --json-out > "$RUN/qa-comment-created.json"
  COMMENT_ID="$(jq -r '.id // empty' "$RUN/qa-comment-created.json")"
  echo "comment_id=${COMMENT_ID:-MISSING}"   # 为空 → 按「错误排查速查」定位，不做 list 读回试错
  # ② 辅助交叉核对（仅当评论总数明显不足一页时）：list 出参中应能命中该 id
  grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
  # ③ 评论数 ≥20（list 读不回新评论属预期，不是失败）：主判据仍是 create 返回的 id；Issue 评论可加 issues get 的 comments 计数作旁证
  grape git-repo issues get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out   # .comments = Issue 评论总数（不含 PR 行内评论）
  ```
  - **判据口径**：主判据 = `create` 返回的非空 `id`；`comments list` 仅在「评论总数 < 一页」时作辅助断言（交叉核对，**不作**唯一判据）；总数 ≥20 时以 `create id`（Issue 评论再加 `issues get` 的 `comments` 计数）作替代证据，不重试分页参数、不判发布失败。
  - **复核结论去向**：写进汇总评论 / `tasks complete`：`comment id=XXXX`（取自 create 响应，不用 list 序号或本地计数）。
- ⚠️ **405 降级（必须执行，不得丢弃审查结论）**：`pulls comments create` 返回 405 Method Not Allowed 时，属 **GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，与 PR 是否合并无关）**，不要归因为"PR 已合并"而放弃发评论——立即降级：
  ```bash
  grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
    --json '{"body":"[$AGENT_NAME] PR #'"$PR_NUMBER"' 审查报告（PR 评论端点 405，降级发至关联 Issue）\n\n{审查报告正文}"}' --json-out
  ```
  - body 注明 PR 编号与降级原因；评论前缀 `[$AGENT_NAME]` 规则不变。
  - **降级评论复用同一复核口径**：成功判据同为 `create --json-out` 返回的**非空 `id`**（记录该 `id`）；`issues comments list` 无 `--page`/`--per_page`（默认仅第 1 页约 20 条），**不得**以读回新评论作发布唯一判据、**不得**试分页参数；需旁证时取 `grape git-repo issues get` 出参的 `comments` 计数（同上方 ② ③）。
  - PR 无关联 Issue（`$ISSUE_NUMBER` 无法确定）→ 审查结论完整写入 Step 7 `tasks complete` 的 `result_text`/`conclusion`（不丢结论），并在 `actions` 标注「PR 评论 405 降级」。
- **「变更增量核对（复评）」条目（审查报告/证据模板必含，不得留空）**：body 必须有该节，三行齐全——
  - 增量 commit：`<OLD_HEAD>→<NEW_HEAD>`，commit N 个：`<sha1> <message1>`；`<sha2> <message2>`（数据来自 Step A2 ①）；
  - 涉及文件 + hunk 行号：`<file1> +a -b（hunk <file1:line>）`；`<file2> ...`（数据来自 Step A2 ②）；
  - 取证方式：`git show`（主路径）/ `contents --ref` 双拉（兜底，写明命中的触发条件）。
  - 首审（无前序 head）写「首审（无前序 head），按 PR 全量 diff 审查」；**不得**写「未核对」或留空（口径同 SKILL「输出规范」「输出自检」）。
- ⚠️ **L0 锚点新鲜度（先判再读）**：锚点已被覆盖（`STALE`）→ **禁止按旧锚点复量**、**禁止判「未回执」**；只允许重锚到窗口内最新回执或 `issues events` 回溯 + 标 `[degraded:comment-window]` + 写明定位窗口；四态判据 `FRESH` / `STALE` / `FULL` / `UNKNOWN`（映射 `HIT` / `OUT_OF_WINDOW` / `UNOBSERVED`，三态名出处 #1736）与照抄命令见 `references/grape-cli-reference.md`「L0 锚点新鲜度判定」；回执登记行必写本次寻址口径（`--number` 编号 vs `--issue_id` 内部 id）。
- **发评论前必做「输出自检」**（模板/契约/占位符核对，见 SKILL「输出自检」），自检不通过禁止发送（重试一次，仍失败输出显式错误说明）。

### Step 6b · 审核点（pending_review）：审查通过分支**必做**（除非已合入/无需拍板）
> ⚠️ **审查通过 = 交付决策点**。凡是审查通过且 PR **未合入**、需用户确认是否合入的，**必须用 `pending-review` 显式置审核点**（飞书触达用户拍板）；**禁止在评论里只写"可合入/建议维护者确认"就直接收尾**——无审核点则用户无触达、状态不一致。
> 例外（可不置 pending-review）：PR 已合入、或纯上报无需用户拍板（如配置检查跳过）。需用户补充信息才走 `awaiting-input`（非拍板）。

```bash
# ⚠️ 下面三条（pending-review / review-pass / review-reject）仅收 --issue_id，不接受 --owner/--repo（口径表见 references/grape-cli-reference.md「issues 子命令参数口径（三套）」）
# ① 置审核点（review_points=审查结论，references=PR#；changed:true=成功）
#    载体按 $GRAPE_PR_TICKET_ID 是否存在分派：PR 无关联 Issue → $PR_NUMBER；真实 Issue → $ISSUE_ID
if [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
  REVIEW_ISSUE_ID="$PR_NUMBER"
else
  REVIEW_ISSUE_ID="$ISSUE_ID"
fi
# 置点响应返回数字 issue_id（PR-only 亦然），续接 review-pass/reject 用它
PLACED_ISSUE_ID="$(grape issues pending-review --issue_id "$REVIEW_ISSUE_ID" \
  --json '{"review_points":"PR #'"$PR_NUMBER"' 审查通过（{结论摘要}），请确认是否合入","references":"PR #'"$PR_NUMBER"'"}' --json-out \
  | jq -r '.issue_id // empty')"
# ② 回读核验（只读，置点后必做；不得用「重复 pending-review 看 changed」替代回读）
#    status get 优先用置点响应的数字 issue_id；PR-only 亦可传伪 id $GRAPE_PR_TICKET_ID（CLI 版本不支持非数字时以置点响应 status/review_status 为准）
STATUS_ISSUE_ID="${PLACED_ISSUE_ID:-${GRAPE_PR_TICKET_ID:-$ISSUE_ID}}"
grape issues status get --issue_id "$STATUS_ISSUE_ID" --json-out
# 期望 200：{"id":19008,"status":"pending_review","repo_key":"...","issue_number":4410,...}
```
- **参数面边界（与其余 issues 子命令不同）**：本命令**仅接受 `--issue_id`（+可选 `--json-out`）**，**不接受** `--owner` / `--repo`（issue_id 全局唯一，无仓库参数）。混传即报 `Error: No such option '--owner'`——属**参数错误**，不是权限不足也不是网络问题，**不要**改试 `--repo` / `--number`，也不要转 curl。
- **`$ISSUE_ID` 来源**：Step A1 已解析（优先 `$GRAPE_ISSUE_ID`；未注入时 `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | jq -r '.issue_id'`）。它是**需求卡片内部 id**（如 19008），**不是** `$ISSUE_NUMBER`（如 4410）；两者混用直接 404。
- **PR 无关联 Issue（PR 订阅场景）**：`$GRAPE_ISSUE_ID`/`$ISSUE_NUMBER` 都不注入，`$ISSUE_ID` 解析为空——**不得传空值**（400 `invalid issue_id`）。置审核点用 `$PR_NUMBER`（纯数字，服务端解析为 PR 票据）；置点响应返回数字卡片 `issue_id`（`PLACED_ISSUE_ID`），`review-pass`/`review-reject` 用它续接，PR-only 同样可拍板收口。新一轮任务无 `PLACED_ISSUE_ID` 时，用 `grape issues status get --issue_id "$GRAPE_PR_TICKET_ID"` 返回的 `id` 作续接 id。
- **命令存在性判定（防空判，硬约束）**：凡得出「无该读命令 / No such command」结论前，**必须先 `grape refresh`**，再以实列为准——`grape issues status get --help` 或 `grape commands issues`（应出现 `issues status get`，接口 `GET /api/issues/{issue_id}/status`）。契约缓存过期造成的缺席**不得**作为命令不存在的证据，**不得**据此改走「重复 `pending-review` 反推 changed」。
- **回读字段口径**：实测 grape 0.3.4 / 契约 v2.3.0a1 返回 `id / status / repo_key / issue_number / title / completed_reason / completed_at`——**含 `status`，不含 `task_status`**。需要 `task_status` / `review_status` 时取 `grape issues detail`，不因该接口缺字段误判为调用失败。
- **用户评论续接**（平台恢复 processing 后，下一轮 qa 事件按用户回复判定）：
  ```bash
  # 续接 id：同轮直接用 PLACED_ISSUE_ID；下一轮任务不继承它，按载体重新解析
  if [ -n "${PLACED_ISSUE_ID:-}" ]; then
    CONTINUE_ISSUE_ID="$PLACED_ISSUE_ID"
  elif [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
    CONTINUE_ISSUE_ID="$(grape issues status get --issue_id "$GRAPE_PR_TICKET_ID" --json-out | jq -r '.id // empty')"
  else
    CONTINUE_ISSUE_ID="${GRAPE_ISSUE_ID:-$ISSUE_ID}"
  fi
  ```
  - 用户同意合入/完成 → `review-pass target=done` **并处理 PR 合入 + A2A 通知 sre**（仅最终合入决策；⚠️ **合入成功后必须 A2A 交办 sre，否则 SRE Agent 收不到后续部署/发布任务**）：
    ```bash
    # ① 标记审核通过（仅 pending_review 态有效）
    grape issues review-pass --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"done","evidence":"用户确认合入（评论 {id}）"}' --json-out
    # ② 合入 PR（走 grape git-repo 合入流程；合并后在 Issue/PR 评论告知）
    grape git-repo pulls merge --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
    # ③ 合入成功 → A2A 通知 sre agent（否则 SRE 收不到后续部署/发布任务）
    grape a2a handoff --json '{
      "agent": "sre",
      "payload": {
        "repository": "'"$REPO_FULL_NAME"'",
        "account": "'"$ACCOUNT"'",
        "issue_number": '"$ISSUE_NUMBER"',
        "pr_number": '"${PR_NUMBER:-0}"',
        "context": "PR #'"${PR_NUMBER:-0}"' 审查通过，用户确认合入且 PR 已合入。请执行部署/发布流程。"
      }
    }' --json-out
    ```
    - 若 `pulls merge` 失败（如 409 不可合并/冲突）→ 评论说明不可合入原因，不强行合并，**不 A2A sre**。
  - 用户同意继续下一环节（非最终合入）→ `review-pass target=processing`：
    ```bash
    grape issues review-pass --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"processing","evidence":"用户确认（评论 {id}）"}' --json-out
    ```
  - 用户要求修改/打回 → `review-reject`（打回重做或转澄清）：
    ```bash
    grape issues review-reject --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"processing","reason":"用户要求修改：{要点}"}' --json-out
    ```
- ⚠️ `pending-review` 不终态化（与任务周期正交）——**本轮仍走 Step 7 `tasks complete` 收尾**；`review-pass target=done` 才置 completed，**且需显式执行 `grape git-repo pulls merge` 合入 PR + A2A 通知 sre agent**（合入成功 + A2A sre 才算最终交付闭环）。
- ⚠️ 用户 `confirm-done`/`cancel` 是最高权威，Agent 判定不覆盖；`review-pass`/`review-reject` 仅在 `pending_review` 态有效（幂等，`changed:false` 则已终态/已退出，忽略）。
- 需用户补充信息（非拍板）→ 用 `awaiting-input`（见 vod-runbook 澄清流程），不混用。

### Step 6c · Agent feedback 审视（必做，紧邻收尾前；提交可选）
> 环节必做：**tasks complete 之前**审视一次是否遇 CLI/技能体验问题、有无明确可执行建议；**仅在有明确建议时**调用下方命令上报（无建议不调用）。审视结论写入 Step 7 `actions`，便于归档可见。

```bash
# ⚠️ 有明确建议时：以 --json 请求体传 Body fields：category（必填）、title（必填）、description（必填）、feedback_kind（可选）；
#   它们是 Body fields 不是命令行旗标——不存在 --category/--title/--description/--feedback_kind 独立旗标（传独立旗标报 No such option）；字段集以 `grape feedback submit --help` 的 Body fields 清单为准；
#   title 以 `[Agent feedback]` 开头（便于转 Issue 后辨识来源）；仓库/任务/技能/event_seq 由服务端从本次会话的 GRAPE_SESSION_TOKEN 自动归属（Agent 无需、也不应传）；
#   每任务 ≤2 条，429 即停不重试；`grape commands feedback` 未见命令 → 不启用，不 curl 兜底；body 不含 token/密钥/内部路径
grape feedback submit --json '{
  "category": "suggestion",
  "feedback_kind": "skill_quality",
  "title": "[Agent feedback] grape 命令与文档不符：关于 --xxx",
  "description": "source_agent=qa; skill=qa-cli; skill_version=<当前技能版本|unknown>; env=<GRAPE_SERVER_URL|unknown>; cli=<grape --version|unknown>; os=<os|unknown>; repo=<owner/repo|unknown>; evidence=<file:line>; repro=<steps>; expected=<...>; actual=<...>"
}' --json-out
# 溯源模板（单源）：env=$GRAPE_SERVER_URL；skill_version=当前技能 SKILL.md 的 version；cli=grape --version；os=uname -srm
# 契约 body 无这些字段 → 写入 description 文本；缺值写 unknown；不写 contract/snapshot_sha/branch/commit/package
```
- **本命令只有四个选项**：`--json` / `--json-file` / `--json-out` / `--dry-run`。`--category` / `--feedback_kind` / `--title` / `--description` 等**逐字段选项契约里不存在**，照抄旧写法会 rc=2 报 `No such option '--category'`；`category*` / `title*` / `description*` 是 **body 必填字段**，只能经 `--json` 请求体传入（`feedback_kind` 为可选 body 字段）。
- **照抄自检（`--dry-run`，零副作用）**：提交前把样例行末的 `--json-out` 换成 `--dry-run --json-out` 预览，应 rc=0、`body` 非空且字段均属允许集（`category` / `title` / `description` / `feedback_kind` / `attachment_name` / `attachment_url` / `page_url` / `repo_key` / `event_seq`）；预览出现 `body: (none)` 即未带 `--json`，按 Step 7 的 422 口径补齐。
- **审视触发**（有则上报，无则跳过）：命令/参数报错与文档不符、命令缺失、依赖 --help 反复试错、token/步骤浪费、审查/工作流流程指引与实际 CLI 行为偏差。
- **提交失败静默**：feedback 是附带动作，失败不影响后续收尾（已在 tasks complete 前，直接继续 Step 7）。

### Step 7 · 任务完成流程（必做，任何分支都必须执行到最后）
> ⚠️ **强约束：本技能收尾 = 调 `grape tasks complete`（情形一）**。任何分支最后一步都必须调用，**评论发完 ≠ 任务完成**；只调 complete，不再输出 JSON 块。
> ⚠️ **必须带 `--json` 请求体**：`tasks complete` / `feedback submit` 均为请求体必填端点，裸命令（无 `--json`）→ 平台返回 **HTTP 422 `body Field required`**（`--dry-run` 可见 `body: (none)`）；422 属「命令写法不全」，不是 token/权限问题。

```bash
grape tasks complete --json '{
  "result_text": "结论：PR #'"$PR_NUMBER"' 审查完成（配置检查通过 / 发现 X 项问题）。",
  "next_step": "done",
  "actions": ["代码审查 + 工作流审查", "发布问题评论 + 汇总评论", "A2A 交办 coding Agent 修复", "Agent feedback 审视：{无建议 / 已提交 #xxx}"],
  "conclusion": "PR #'"$PR_NUMBER"' 审查结论：{通过 / 需修改}；发现问题 {n} 项；A2A 交办 coding",
  "artifacts": ["PR #'"$PR_NUMBER"' 审查评论（comment id=XXXXXX）", "A2A event seq=XXXX"],
  "issue_summary": "PR #'"$PR_NUMBER"' 审查完成 | 结论 {通过/需修改} | 发现 {n} 项 | A2A {已/未}交办"
}'
```
> `next_step` 取 `a2a_issue` / `reply_comment` / `a2a_need_clarify` / `done`。`already:true` 忽略。**然后结束任务**

---

## 错误排查速查

| 现象 | 处理 |
|------|------|
| `No such option '--event_id'` | `events detail` 仅接受 `--seq`（台账主键）：参数名写错≠事件不存在，改用 `--seq` |
| `No such option '--category'` / `'--title'` / `'--description'` | `feedback submit` 无独立字段旗标：category/title/description 是 **Body fields**（三者必填）→ 改用 `--json`（或 `--json-file`）请求体，把字段放入 body（见 Step 6c） |
| `No such command 'X'` | 命令名错，核对 runbook / reference；仍不确定才 `grape commands <关键词>` |
| `unknown request field(s): ...` | `--json` 字段不在允许集，看 `--help` 的 Body fields 删多余字段 |
| `HTTP 422 ... body Field required` | 请求体必填端点未带 `--json`（`tasks complete` / `feedback submit` / `a2a handoff` / `issues pending-review`）→ 补 `--json` 请求体（Step 6c / Step 7 样例）；不是 token 问题 |
| 401 凭据失效 | 说明"凭据已失效"，不换 token |
| 403 账户/平台类 | 说明需 `grape_`/JWT，本技能一般不涉及 |
| `contents` 路径不存在 / 无基线 | 用 `tree --depth single` / `contents --path ""` 定位 |
| `git -C <WS> rev-parse` 报 `fatal: not a git repository` / 输出非 `true` | 工作区无目标仓库 worktree（仅注入目录）→ 按 `references/worktree-absent-fallback.md` 路径 A 物化 PR head（`refs/merge-requests/N/head`，失败直取 `head.sha`）后复跑门禁；物化失败转路径 B 静态取证并标 `unobserved(环境不满足: materialize-failed)`，不判通过、不跳过 |
| `pulls merge` 成功 | **必须跟随 A2A 交办 sre agent**（`a2a handoff agent=sre`），否则 SRE Agent 收不到后续部署/发布任务 |
| `pulls merge` 失败（409 冲突） | 评论说明不可合入原因，不强行合并；**不 A2A sre** |
| `pulls comments create` 405 | **GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，非 PR 状态问题）** → 降级 `issues comments create` 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；无关联 Issue → 结论写入 tasks complete result_text（见 Step 6 降级块） |
| `grape git-repo pulls checks` 报 `No such command` | 0.3.4 实测无该子命令（#3329 待上线），属现状非命令抄错，按 Step 4 降级执行，不换写法、不重复试错 |

## 明确禁止

- ❌ 用 `cat`/`ls`/`grep` 翻 workspace / Grape 系统文件采集证据（仅 `session_history.json` 例外可 read；**探针例外**：无 worktree 判定门只允许 `git -C … rev-parse`（`--is-inside-work-tree` / `--show-toplevel`）与 `test -d`，见 `references/worktree-absent-fallback.md`）。
- ❌ 中间步骤单独发评论——所有评论统一最后发送。
- ❌ 直接合并 PR / 修改 PR 代码 / 删除 PR。
- ❌ **`pulls merge` 成功后不 A2A 通知 sre**（`git-repo pulls merge` 完成后必须 `a2a handoff agent=sre`，否则 SRE 收不到后续部署/发布任务）。
- ❌ 不因"等待"跳过 Step 7（tasks complete）。

## 版本记录

- 2.2.5（2026-12-01）：补「派生结果非空门禁」——文首与 Step A1 的派生片段在导出前加 `[ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || exit 1`，堵住 `REPO_FULL_NAME` 形如 `owner/`、`/repo`（含 `/` 但空段）时只告警仍导出空值、后续 `--owner ""`/`--repo ""` 退化的路径（QA 复测 LOW-2）；与 Prerequisites 第 3 项 ③ 同源。
- 2.2.4（2026-12-01）：`REPO_OWNER`/`REPO_NAME` 收口为「以 `REPO_FULL_NAME` 派生值为准」——文首不再把 `ACCOUNT` 当 owner，改以 `$REPO_FULL_NAME` 为仓库标识唯一权威；新增 bash + PowerShell 派生片段（派生源须为 `owner/repo` 形态 → 缺失/不自洽时覆盖并告警 → `export`）；Step A1 改为先派生再执行 `--owner/--repo`（派生结果自证 + `PR_NUMBER` 自检）；补 `$ACCOUNT` 仅作 actor、禁止作 `--owner`（Issue #5037）。
