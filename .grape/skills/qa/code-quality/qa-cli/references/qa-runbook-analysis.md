# QA-CLI 分析走查表（runbook · Step A0–A4）

> 本文件承载 **Step A0–A4 分析阶段**；执行阶段（Step 1–7）见 `qa-runbook.md`，命令发现降级与错误速查（含 429 重试口径）见 `qa-troubleshooting.md`。
>
> **版本来源（version_source）**：以 `$GRAPE_WORK_BRANCH` 为开发基线；注入副本若与本基线不一致，以基线为准重读（`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "skills/qa/code-quality/qa-cli/references/qa-runbook-analysis.md" --ref "$GRAPE_WORK_BRANCH" --json-out`）。

> 目的：把 QA Agent 审查 PR 的**每一步要做什么 + 用哪条确切命令**固化下来，Agent **照着执行、不要查 `--help` / `grape commands`**。
> 环境变量可直接使用：`$ISSUE_NUMBER`、`$PR_NUMBER`、`$REPO_FULL_NAME`（owner/repo，**仓库标识的唯一权威**）、`$GRAPE_SCENE_ID`（当前场景）、`$GRAPE_WORK_BRANCH`（目标分支）、`$GRAPE_SESSION_TOKEN`/`$GRAPE_SERVER_URL`（grape 自动读取）；`$REPO_OWNER`/`$REPO_NAME` **注入可能为空或不是仓库属主**，缺失或与 `$REPO_FULL_NAME` 不自洽时**一律取派生值**（见下方派生片段）。`$ACCOUNT` 只是 webhook 触发人 `actor`，**不是 owner，禁止当仓库 owner 传入**。目标合入分支统一解析为 `$WORK_BRANCH`（Step A1 取 PR base，缺省仓库默认分支）。
> **评论前缀硬规**：评论 body 一律以 `[$AGENT_NAME]`（当前 Agent 名）开头；构造 `--json` body 时用双引号使 `$AGENT_NAME` 展开。
> ⚠️ **仓库标识派生（任何 `git-repo`/`issues` 命令之前先执行）**：本 runbook 各步骤是**独立 shell 块**，派生值必须 `export` 才能带进后续块；`REPO_OWNER`/`REPO_NAME` 缺失或与 `REPO_FULL_NAME` 不自洽时按派生值覆盖并告警（自洽值不覆盖）：
> ```bash
> [[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
> { [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
> { [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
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

#### `issue_comment` 来件 · 跨副本派发回执幂等闸（判定键 `(repo_key, issue_id, comment_id)`）

> 适用范围：**仅 `issue_comment` 事件轮**；`a2a_event` / `pull_request_*` / `push` / `note_hook_pr` 不走本块，直接按下方事件分支处理。
> 位次：`issue_comment` 来件的**档位顺序与 reason 以 Step A0b（唯一定义处）为准**；本块是其中档 1（comment-replay）的判据来源（判定键 `(repo_key, issue_id, comment_id)`），不另立位次，也不与指纹折叠闸 / 入口分派判据竞争序号。记账载体 `../.qa_dispatch_seen/{repo_key}#{issue_id}#{comment_id}.json` 是档 1 的专用短接载体（纯本机文件、零平台写、不入库）；档 2–5 与指纹索引统一用 Step A0b 的 `.qa_suppress/` 载体，不新增第三套。

- **判定键**：`repo_key` = `$REPO_FULL_NAME`（`/` 归一为 `__`，保证单文件不复成子目录）；`issue_id` = 来件所属 Issue **编号**（`$ISSUE_NUMBER`，**不用**卡片内部 id——后者跨会话漂移，作键会把同一来件判成新件）；`comment_id` = 本次来件的评论 id（`grape git-repo issues comments list` 的十进制 `id`，**禁止**窗口序号 / 正文 `#数字` / 行内位置）。
- **命中 → 只记账不回执**：载体已存在即 `idempotent`，`hits+=1`、`last_seen` 覆盖，`result_text` 记 `idempotent=true key=<sha8>`；**不评论、不置审核点、不 A2A、不进 Step 1–6**，直接 Step 7。未命中 → **先落载体再放行**（`comment_id` / `key` / `peer_role` / `first_seen` / `hits=1`），防同轮重入。
- **自署名免回（回声准入）**：来件正文**首个非空行**以 `[QA Agent]` 开头（`【QA Agent】` 等价，全角空白与连续空白归一）→ 免回执，账 `peer_role=self self_signed=true`，`result_text` 记 `self_signed=true key=<sha8>`；本 Agent 自身回执一律 `[$AGENT_NAME]` 前缀，两者同域同义。
- **人类评论豁免（不误杀）**：无任何 `[Xxx Agent]` 署名前缀 → 按人类来件照常放行并回执，账 `peer_role=human`；**不得**因「同 Issue 同文案」把人类评论判成回声。
- **降级（不静默折叠）**：`comment_id` 缺失 / 非数字 / 取数失败，或载体不可写 → 按普通来件放行回执，`result_text` 记 `degraded=true reason=<comment-id-unreadable|seen-unwritable>`；载体随工作区回收丢失时最多多一次回执（回到现状，不自增殖），**不宣称跨副本保证**（跨副本治本属平台派发层，非本仓验收）。
- **回归用例三则（逐字可查证，验收按此复跑）**：
  1. **双域同 comment_id**：首件放行 → 回执 1 条；同一 `(repo_key, issue_id, comment_id)` 经另一副本域名再次落同一工作区 → 回执 0 条、审核点 0、A2A 0，`result_text` 记 `idempotent=true key=<sha8>`。
  2. **自署名**：来件首行 `[QA Agent] ...` → 回执 0 条，`result_text` 记 `self_signed=true key=<sha8>`。
  3. **人类评论不误杀**：来件无 Agent 署名前缀 → 回执 1 条（照常，不被折叠），`result_text` 记 `peer_role=human`。

```bash
# ① 判定键与载体（COMMENT_ID 优先事件注入值；缺省按 comments list 取末条）
COMMENT_ID="${COMMENT_ID:-${EVENT_COMMENT_ID:-${ISSUE_COMMENT_ID:-}}}"
COMMENTS_JSON="$(grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); c=d.get("comments",[]) if isinstance(d,dict) else d; print(json.dumps(sorted(c,key=lambda x:x.get("created_at",""))))')"
if ! printf '%s' "$COMMENT_ID" | grep -qE '^[0-9]+$'; then
  COMMENT_JSON="$(printf '%s' "$COMMENTS_JSON" | python3 -c 'import json,sys; a=json.load(sys.stdin); print(json.dumps(a[-1] if a else {}))')"
  COMMENT_ID="$(printf '%s' "$COMMENT_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); v=d.get("id"); print("" if v is None else v)')"
else
  COMMENT_JSON="$(printf '%s' "$COMMENTS_JSON" | python3 -c 'import json,sys; a=json.load(sys.stdin); i=sys.argv[1]; print(json.dumps(next((x for x in a if str(x.get("id",""))==i), {})))' "$COMMENT_ID")"
fi
REPO_KEY="$(printf '%s' "$REPO_FULL_NAME" | sed 's|/|__|g')"   # POSIX sh 兼容：/ → __（避免 bash-only 替换）
KEY8="$(printf '%s|issue#%s|%s' "$REPO_KEY" "$ISSUE_NUMBER" "$COMMENT_ID" | sha256sum | cut -c1-8)"
SEEN="../.qa_dispatch_seen/${REPO_KEY}#${ISSUE_NUMBER}#${COMMENT_ID}.json"

# ② 署名判定（首个非空行；[QA Agent]/【QA Agent】/[$AGENT_NAME] → self；其它 [Xxx Agent] → other_agent；无署名 → human）
FIRST_LINE="$(printf '%s' "$COMMENT_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("body","") or "")' | awk 'NF{print; exit}' | sed -E 's/^[[:space:]　]+//')"
case "$FIRST_LINE" in
  "[QA Agent]"*|"【QA Agent】"*|"[$AGENT_NAME]"*) PEER_ROLE="self" ;;
  \[*Agent\]*|【*Agent】*) PEER_ROLE="other_agent" ;;
  *) PEER_ROLE="human" ;;
esac

# ③ 幂等闸：已存在 → 只记账不回执（直接 Step 7）；否则先落账再按 peer_role 放行/免回
if [ -n "$COMMENT_ID" ] && [ -f "$SEEN" ]; then
  python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); d["hits"]=d.get("hits",0)+1; d["last_seen"]=sys.argv[2]; json.dump(d,sys.stdout)' "$SEEN" "$(date -Is)" > "$SEEN.tmp.$$" 2>/dev/null && mv "$SEEN.tmp.$$" "$SEEN"
  echo "idempotent=true key=$KEY8"   # result_text 同值；不评论/不置审核点/不 A2A
elif [ -z "$COMMENT_ID" ]; then
  echo "degraded=true reason=comment-id-unreadable"   # 按普通来件放行回执
else
  mkdir -p ../.qa_dispatch_seen && printf '{"comment_id":"%s","key":"%s","peer_role":"%s","first_seen":"%s","hits":1}\n' \
    "$COMMENT_ID" "$KEY8" "$PEER_ROLE" "$(date -Is)" > "$SEEN" || echo "degraded=true reason=seen-unwritable"
  case "$PEER_ROLE" in
    self) echo "self_signed=true key=$KEY8" ;;          # 免回执：不评论/不置审核点/不 A2A
    *)    echo "peer_role=$PEER_ROLE key=$KEY8" ;;      # 放行回执
  esac
fi
```

- 事件为 `a2a_event` → 从 prompt「A2A 目标 PR：#N」/前序摘要提取 `$PR_NUMBER`；跳过 Step A1（PR 配置检查）；变更以首次审查处理。
- `pull_request_opened` → 执行 Step A1 配置检查。
- `pull_request_updated` / `push` / `note_hook_pr` → 跳过配置检查（已在创建时查过）。

- `issue_comment` → 先过 **Step A0b 判定阶梯**（判据、字段与载体 schema 的唯一定义处）：命中即 `folded=true` 折叠收尾（零评论 / 零审核点 / 零 A2A）；未命中再按下方解析关联 PR 编号并按对应事件类型继续。

- **`issue_comment` 事件轮 · PR 编号解析（判据 A 的前置解析细节，只做一次）**：本段只补「PR 编号怎么拿到」；A/B 分派判据、判据 A 回执主通道与判据 B 收尾模板见下方 `issue_comment` 入口分派（判据 A / 判据 B），不重复定义。
  - ⚠️ **空值前置判断（硬约束）**：`issue_comment` 下 `$PR_NUMBER` **可能未注入（空值）**。**空值禁止直接调用** `grape git-repo pulls get --number "$PR_NUMBER"`——空值请求返回 `HTTP 404`，与本仓库「PR 不存在」的 404 属同类响应，文案里没有「编号为空」的信息（Issue #249 的 `qa:issue_comment` 复核轮实测两者同文案，Agent 只能自行从评论文本推断出 PR 编号才走通）；**不得用空值调用探测 PR 是否存在**，必须先判空再取编号。
    ```bash
    echo "PR_NUMBER=${PR_NUMBER:-(空)}"   # 仅回显是否为空；为空 → 走下方提取链，不得直接 pulls get
    ```
  - **PR 编号四级提取链（按优先级，命中即停，判据机械可判）**：

    | 级别 | 来源 | 判定 | 结果 |
    |------|------|------|------|
    | ① | 注入值 `$PR_NUMBER` | 非空 → 直接用，不再解析 | 命中 → 跳过 Step A1，从 Step A2 起复审 |
    | ② | prompt「A2A 目标 PR：#N」/ 前序 Agent 摘要 | 与 `a2a_event` 分支同口径 | 同上 |
    | ③ | Issue 评论文本「PR #N」「复核 PR #N」「PR #N（链接）」 | 最新评论命中 + `pulls get` 校验 `state=open` | 同上 |
    | ④ | `pulls list --state open` 关联匹配兜底 | 按 Issue 关联（body / title / `feat/issue-N`）**唯一命中** | 同上 |
    | — | 四级全未命中 / ③ 命中但非 `open` / ④ 多命中 | — | **无 PR → 判据 B（纯 Issue 评论入口）** |

    ```bash
    # ① 注入值
    PR_CANDIDATE="${PR_NUMBER:-}"

    # ② prompt / 前序摘要（PROMPT_TEXT = 本次事件 prompt 原文，与 a2a_event 分支同口径）
    #    PR_CANDIDATE="$(printf '%s' "$PROMPT_TEXT" | grep -oE 'A2A 目标 PR[^0-9]{0,4}#?[0-9]+' | sed -n 's/.*[^0-9]\([0-9][0-9]*\)$/\1/p' | head -1)"

    # ③ Issue 评论文本（最新评论优先；兼容「PR #N」「复核 PR #N」「PR #N（url）」）
    if [ -z "$PR_CANDIDATE" ]; then
      PR_CANDIDATE="$(grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out \
        | python3 -c 'import json,sys; d=json.load(sys.stdin); c=d.get("comments",[]) if isinstance(d,dict) else d; c=sorted(c,key=lambda x:x.get("created_at",""),reverse=True); print("\n".join((x.get("body","") or "") for x in c))' \
        | grep -oE 'PR[[:space:]]*\[?#[0-9]+' | grep -oE '[0-9]+' | head -1)"
      # 校验：编号须真实存在且仍为 open（已合入/关闭的 PR 无复审语义，候选作废并继续 ④）
      if [ -n "$PR_CANDIDATE" ]; then
        STATE="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_CANDIDATE" --json-out 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("state","") or "")')"
        [ "$STATE" = "open" ] || { echo "③ 候选 PR #$PR_CANDIDATE state=${STATE:-未知} → 作废，继续 ④"; PR_CANDIDATE=""; }
      fi
    fi

    # ④ pulls list 关联匹配兜底（唯一命中才采用；多命中 → 无法确定，按判据 B 处理）
    if [ -z "$PR_CANDIDATE" ]; then
      PR_CANDIDATES="$(grape git-repo pulls list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state open --per_page 100 --json-out \
        | python3 -c 'import json,sys,re; n=sys.argv[1]; d=json.load(sys.stdin); a=d if isinstance(d,list) else d.get("pulls",d.get("data",[])); p=re.compile(r"#"+re.escape(n)+r"([^0-9]|$)|issue-"+re.escape(n)+r"([^0-9]|$)"); print("\n".join(str(x.get("number")) for x in a if p.search((x.get("body") or "")+" "+(x.get("title") or "")+" "+(x.get("source_branch") or ""))))' "$ISSUE_NUMBER" | sort -u | tr '\n' ' ')"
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

  - **`issue_comment` 入口分派（判据 A / 判据 B，判定在 PR 编号解析之后）**：
    - **判据 A（命中 open PR，`$PR_NUMBER` 解析后非空）→ 从 Step A2 起复审**：跳过 Step A1（PR 配置检查），变更按首次审查处理。若 `pulls get` 返回 404，提示写「PR #N 不存在或不可见」，与「未解析到 PR 编号」**分开表述**。
      - **回执主通道（硬口径，唯一）**：`issue_comment` 触发且判据 A 命中的复审，审查报告**只发触发事件的 Issue 评论**——`grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER"`；body 首行须标注所审 PR 编号（如「所审 PR #52」）并引用触发评论（`comment_id` / 原评论摘要）。**单轮只产出一条主回执**，不得两通道同时发同一报告。
      - **PR 行内评论降为旁路**：默认不发；仅在 Issue 评论通道明确不可用（`$ISSUE_NUMBER` 为空、`grape git-repo issues comments create` 返回 405 / 权限不可写）时按降级条件改发 PR 行内，并在 body 注明降级原因与所审 PR 编号。发布命令模板与成功判据见 `qa-runbook.md` Step 6「`issue_comment` 触发轮分支」。
    - **判据 B（四级全未命中 / 无 open PR）→ 纯 Issue 评论入口收尾**：只回复 Issue + `tasks complete`（不置审核点、不发起 A2A）；提示文案固定为「未从本次评论 / prompt 解析到可关联的 PR 编号（判据 A 未命中），本次仅做 Issue 答复」，**不得**写成「PR 不存在」——后者只在拿到具体编号且 `pulls get` 返回 404 时使用。

- **`issue_comment` 入口 · 评论作者与人工指令机械判定（在 PR 编号解析之后）**：`issue_comment` 事件在解析到 `$PR_NUMBER` 后，取**最近一条**评论的 `user.login` + `body` 与 PR `head.sha`，按下表**自上而下首个命中即生效**路由（判定先于入口 A/B 分派；与 #1368 同段并集、不覆盖其分派判据）：
  ```bash
  # 最近一条评论的作者与正文（`grape git-repo issues comments list` 顶层是 {"comments":[…]} 信封；第 1 页已按 created_at 倒序，sort_by 仅作机械兜底）
  COMMENT_JSON="$(grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); c=d.get("comments",[]) if isinstance(d,dict) else d; c=sorted(c,key=lambda x:x.get("created_at",""),reverse=True); print(json.dumps(c[0] if c else {}))')"
  COMMENT_AUTHOR="$(printf '%s' "$COMMENT_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("user") or {}).get("login","") or "")')"
  COMMENT_BODY="$(printf '%s' "$COMMENT_JSON" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("body","") or "")')"
  echo "comment_author=${COMMENT_AUTHOR:-<无>} body_len=${#COMMENT_BODY}"

  # ① 作者判定：与 $BOT_USERNAME 同名，或以 bot / agent 结尾（大小写不敏感）→ Agent 作者
  IS_AGENT_AUTHOR=0
  if [ -n "$COMMENT_AUTHOR" ]; then
    if { [ -n "${BOT_USERNAME:-}" ] && [ "$COMMENT_AUTHOR" = "$BOT_USERNAME" ]; } \
       || printf '%s' "$COMMENT_AUTHOR" | grep -qiE '([_-]?bot|[_-]?agent)$'; then
      IS_AGENT_AUTHOR=1
    fi
  fi

  # ② 人工指令判定：**只对非 Agent 作者生效**——Agent 报告普遍含「修改/合并」等词，若一并计入则短路段永远无法命中（Issue #4369 根因）；
  #    并排除 QA 自身发出的 [qa-awaiting-human] 提示（其正文含「合入/驳回」，不得反判为人工指令）
  MANUAL_DIRECTIVE=0
  if [ "$IS_AGENT_AUTHOR" = "0" ] && [ -n "$COMMENT_BODY" ] \
     && ! printf '%s' "$COMMENT_BODY" | grep -qF '[qa-awaiting-human]'; then
    if printf '%s' "$COMMENT_BODY" | grep -qiE '合入|合并|同意|驳回|打回|修改|approve|merge|reject|close'; then
      MANUAL_DIRECTIVE=1
    fi
  fi
  echo "is_agent_author=$IS_AGENT_AUTHOR manual_directive=$MANUAL_DIRECTIVE"

  # PR head 与本机上次审查标记比对（标记缺失 ≠ 首审：须与报告 review_head_sha 合判，三分支见 Step A2）
  NEW_HEAD="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha","") or "")')"
  OLD_HEAD="$(cat "${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state/pr-${PR_NUMBER}.sha" 2>/dev/null)"
  [ -n "$OLD_HEAD" ] || OLD_HEAD="$(cat ../.last_pr_review/${PR_NUMBER}.sha 2>/dev/null)"
  echo "old=${OLD_HEAD:-<无>} new=${NEW_HEAD:-<无>}"
  ```

  | 判定（只判最近一条评论，机械可判；**自上而下首个命中即生效**） | 路由 |
  |------|------|
  | **PR head ≠ 上次审查标记 `../.last_pr_review/${PR_NUMBER}.sha`，或标记缺失，或存在新提交**（最高优先级，先判本行） | → **不短路**：按 `pull_request_updated` 语义从 Step A2 起走审查——head 已变化时即使评论为 Agent 发出也不得短路，否则吞掉新提交 |
  | **`IS_AGENT_AUTHOR=0` 且 `COMMENT_AUTHOR` 非空**（用户/维护者等非 Agent 账号；`MANUAL_DIRECTIVE=1` 即人工合入/驳回指令） | → **不短路**：用户评论照常从 Step A2 起走审查；`MANUAL_DIRECTIVE=1` 时按 Step 6b「用户评论续接」三分支执行（人工指令判定词表：`合入`/`合并`/`同意`/`驳回`/`打回`/`修改`/`approve`/`merge`/`reject`/`close`） |
  | 以上两行均未命中，且 `IS_AGENT_AUTHOR=1`（与 `$BOT_USERNAME` 同名，或以 `bot`/`agent` 结尾）**且** `MANUAL_DIRECTIVE=0` | → **Step 6b 短路段**（只读核对 + 幂等提示）：不重走审查链、不重复置审核点、不 A2A。**Agent 作者的评论一律不计人工指令**——否则 Agent 报告里的「修改/合并」会把短路段永久堵死 |
  | 空评论文本 / 无法判定作者（`COMMENT_AUTHOR` 为空） | → 按**不短路**处理（宁可复审，避免误杀）；从 Step A2 起走审查 |

- ⚠️ **工作区无目标仓库 worktree**（只剩 `.skills/`/`.project-info/` 注入目录，或会话 git 只读 `GRAPE_GIT_WRITABLE=false`）→ 进入 Step A1 前先过判定门 `git -C <WS> rev-parse --is-inside-work-tree`（+ `--show-toplevel` 防外层父仓库假 present），命中 `absent` 按 `references/worktree-absent-fallback.md` 路径 A 物化 `pulls get` 的 `head.sha` 后单次前台复跑门禁；门禁入口**按仓探测**（`scripts/run-checks.sh` → `scripts/check-all.sh` → 组成门禁 → `unobserved`），不先假设 `run-checks.sh` 存在；物化失败转路径 B 静态取证并标 `unobserved(环境不满足: materialize-failed)`；**不得**因「工作区没有代码」判通过或跳过。

#### `issue_comment` 来件 · 同构收讫件三判据（comment_id 首位 / 收讫件签名 / 无新增读数）

> 位次来源：本节的判据 1–3 是 Step A0b 阶梯的**档位判据来源**（判据 1→档 1，判据 2+3→档 3），**不另立位次**；档位顺序、档 4 terminus 与档 5 回执预算统一以 Step A0b 唯一定义为准。键表载体 `../.qa_suppress/{repo_key}#{issue_or_pr}.json`（纯本机、零平台写、不入库）与 Step A0b 共用，不另立第二套。
> **依赖与未合入降级（仅约束本小节 ③④⑤ 历史路径）**：③④⑤ 与 #1458 折叠档是本节旧路径的依赖描述，仅在**未启用 Step A0b** 的历史环境沿用 `rule=baseline-pending`；当前口径由 **Step A0b 各档自持**生效，不引用、不重复定义、不记 `baseline-pending`。判据 1–3 始终独立生效。
- **判据 1 · `comment_id` 首位判定键（命中即决）**：取 `grape git-repo issues comments list --json-out` comment 对象 `id`（十进制整数字符串；禁止窗口序号 / 正文 `#数字` / 行内位置）；`delivery_key = sha256("$REPO_FULL_NAME|issue#N 或 pr#N|comment_id")[:8]`，键表 append-only 集合 `handled_comment_ids` **先写入、后执行审查**（防同轮重入）。命中 → `folded=true rule=comment-id key=<sha8>`，仅 `hits+=1`，不评论、不置审核点、不 A2A，不算 `body_hash`/`conclusion_fp`/`readings_fp`、不进 Step 1–6。缺失/非数字/取数失败 → `key_source=degraded`，改按**普通来件**判定并**放行不折叠**（不引用 7 字段回声准入键，该键随 #1461 小节合入后才可用），`result_text` 记 `key_source=degraded reason=comment-id-unreadable`。
- **判据 2 · 收讫件签名（receipt-signature，仅本 Agent 自身来件 `peer_role=self` 生效）**：正文 `strip` → 取首个非空行 → `【】`→`[]`、全角空格→半角 → 压缩连续空白 → 大小写不敏感后，行首逐字命中前缀表 `[QA Agent] 收讫登记` / `【QA Agent】收讫登记`（前缀后允许任意正文）；无「登记」/非行首/不在首个非空行 → 不算签名，按普通来件判定。`peer_role=peer`（对端来件）仅当 #1464 terminus 小节合入时走其口径；未合入按普通来件判定并放行，不用本签名。命中且 #1458 registration-receipt 折叠档已合入 → 进入该折叠档（动作不重复定义），追加记账 `receipt_signature=qa-receipt-registration`；#1458 未合入 → 只用判据 3 的 `readings_fp` 单独决定是否折叠。
- **判据 3 · 无新增读数三要素合并指纹 `readings_fp`**：R1 PR 元数据 = `grape git-repo pulls get` 的 `state|head.sha|base.sha`（纯 Issue 轮占位 `-`）；R2 变更面 = `grape git-repo pulls files` 的 `sorted(filename)|Σadditions|Σdeletions`；R3 结论 = `review_points` 状态**单要素**（#1447 `conclusion_fp` 合入后作为附加要素并入；未合入只按 `review_points` 计算，不引用 `conclusion_fp`）；`readings_fp = sha256(join("|", [R1, R2, R3]))[:8]`，键表同存 `readings_fp`、`first_seen`。折叠合取：**签名命中 ∧ `readings_fp` 与上次相同** → 折叠（不评论、不置审核点、不 A2A），`result_text` 记 `folded=true rule=receipt-signature no_new_reading=true key=<sha8>`；任一未命中、或任一 R 取数失败/分页不全（`readings_fp=unknown`）→ **放行**并记 `readings=unknown`，不得静默按 0 计。放行例外（任一命中即放行并把该键 `hits` 清零）：R1/R2/R3 任一变；人类作者含决定词（沿用 #1458 e 条逐字表，该表未合入时按「作者非 `$BOT_USERNAME` 且含 通过/驳回/同意/拒绝/合并」判定）。
- **验收用例（Issue #247 十轮窗口）**：comments 203206492 / 203206550 / 203206742 / 203207275 共 20 条（10 轮，同 head/base/files/结论）重放 → QA 侧新增 `[QA Agent]` 评论 ≤2 条（首条回执 + 至多一条 terminus），第 3 轮起 0 条；同一 `comment_id` 连投 5 次 → 仅处理 1 次，其余 `rule=comment-id`（评论/A2A/审核点均 0）；10 轮派发事件 ≤ 轮次 + 1；R1/R2/R3 任一变更后投递同构件 → 放行产出新回执、`hits` 清零。

### Step A0b · issue_comment 判定阶梯（唯一定义处）
> `issue_comment` 来件（含对端回执、自侧回派）在进入 Step A1–A3 之前先过本阶梯：**前档命中即停**，命中即 `folded=true` 静默折叠——不发评论、不置 pending-review、不 A2A。SKILL 硬规则表 / Step 6 / Step 7 只引用本小节，**不复述**字段与档位。

- **串（chain）定义**：`(repo, issue_or_pr, head_sha, chain_epoch)` 即一条串；`chain_epoch` 为该串纪元（从 0 起，同串内每次「放行例外重开」`+1`，重开后预算清零，使「重开新串」可落键）；`receipts` 与 `terminus` 均按串记账（同一串内本侧自动回执 ≤2、终止声明 ≤1，见下）。
- **快判三元组（先查）**：`(incoming_comment_id, head_sha, conclusion_fp)`——「同一条评论重放」的零成本判重；未命中再落 7 字段键。
- **7 字段判定键**：`(repo, issue_or_pr, head_sha, conclusion_fp, peer_role, author, body_hash)`。`issue_or_pr`=issue/PR 编号（同义旧名 `target` 不再使用）；`peer_role` ∈ `self`/`peer`/`unknown`；`conclusion_fp`=结论行数字归一化（数字→`#`）叠加审核点状态后、去引文/空白/标点的 **sha256 前 8 位**（读数仅方向互换不算新结论）；`body_hash`=去引用块（`>` 行）后归一化体的 **sha256 前 8 位**；记账展示统一 `key=<sha8>`。
- **键复用声明（只做加法）**：本小节是本阶梯判据、字段与载体 schema 的**唯一定义处**；后续只许按本小节口径**追加字段**（不得另立键集、不得改字段名、不得另建一处同义阶梯）。判定键只用于同义匹配与折叠（档 3），**不承担 `receipts` 预算**，不新增第二套键集。
- **`peer_role` 派生（角色前缀为主判据，作者域兜底）**：① **去引用块（`>` 行）后**正文首个 `[...]` 角色前缀 = `$AGENT_NAME` → `self`；前缀 ∈ 已登记 Agent 角色名且 ≠ 本侧 → `peer`；② 无前缀时兜底：正文自称 `$ACCOUNT` 同本域 → `self`，作者登录名同对端域 → `peer`；③ 均不成立 → `unknown`。**共享 bot 账号（如 `grape_bot`）落评时作者名恒等于 `$ACCOUNT`，不得据作者名判 `self`**；`unknown` **不等于放行**（不在放行例外内），仍须过档 1–5。
- **载体**：`../.qa_suppress/{repo_key}#{issue_or_pr}.json`（首次使用前 `mkdir -p ../.qa_suppress`）；档 1 的专用短接载体 `../.qa_dispatch_seen/{repo_key}#{issue_id}#{comment_id}.json` 见 Step A0（本小节只记「唯一定义处」载体，不重复其判定键）。
  - 记录 schema：`{key, issue_or_pr, incoming_comment_id, head_sha, conclusion_fp, body_hash, peer_role, author, chain_epoch, first_seen, last_seen}`（`key` 属同义折叠索引）。
  - 串级预算记录：`{repo, issue_or_pr, head_sha, chain_epoch, receipts, terminus, first_seen, last_seen}`（`receipts` 与 `terminus` 按串）。
  - 档 3 的指纹命中走 `(repo, issue_or_pr, head_sha)` **前缀索引**查表。

| 档 | 判据 | 命中动作 / 记账 |
|----|------|----------------|
| 0 | `peer_role=self`（角色前缀判为自侧，见上方派生规则） | 直接折叠，**不进** Step A1–A3 与审查走查；`reason=self-echo`（零评论 / 零 A2A / 零审核点） |
| 1 | `incoming_comment_id` 已在键表（同一条评论重放） | 折叠；`reason=comment-replay` |
| 2 | 登记型回执 **a–f 全满足**（仅收讫 / 已登记 / 入档表述，无结论、无新读数，#1458） | 折叠；`reason=registration-receipt` |
| 3 | `body_hash` 或 `conclusion_fp` 命中前缀索引（同义回执，#1447 E1/E2、#1436） | 折叠；`reason=echo` |
| 4 | `terminus=true`（#1464 已置位） | 折叠；`reason=terminus`；同串其后一律静默（**放行例外恒优先**：人类决定词 / `head_sha` 变更命中即覆盖本档并按新串重开，`chain_epoch+1`） |
| 5 | `receipts ≥ 2` 且 `terminus=false`（#1461 串级回执预算） | 折叠；`reason=budget-exhausted` |

- **reason 优先级裁定**：档位仍按 0→5 顺序判定，但 `terminus=true` 时**无论先命中档 3 还是档 4，`reason` 一律记 `terminus`**；预算档**只在 `terminus=false` 时生效**，避免终止后仍记 `budget-exhausted`。
- **放行例外（任一命中即不计折叠、该串 `receipts` 清零、`chain_epoch+1`、照常走审查与回执）：恒优先于档 4 terminus**，命中即按新串重开并置 `terminus=false`。人类作者含决定词（确认 / 同意 / 合入 / 打回 / 继续 / 关闭 / 驳回 / 重新，命中回执另记 `human_exempt_emitted`，不计入 `receipts` 预算）；`head_sha` 变更（按新串重开）；审核点状态变化；新 Critical·Required；新证据（commit·文件·读数·测试结果）；明确提问或新请求；`conclusion_fp` 变化。
- **限次口径（唯一一套，按串）**：预算与读数统一到「串」作用域——`receipts` 计**本侧在 `(repo, issue_or_pr, head_sha, chain_epoch)` 串上已发出的评论条数**（普通回执 + 终止声明），**同一串 `receipts ≤ 2`**；**每串至多一条终止声明**（`terminus ≤ 1`）；终止声明占用该串第 2 条额度（不额外 +1），发出当轮即置 `terminus=true`；7 字段判定键只决定是否同义折叠（档 3），**不承担预算**。**触发条件**：同串第 2 条未被例外放行的非折叠来件即发终止声明并置 `terminus=true`（#1464 未合入不影响——本档各档自持）；`terminus=true` 后同串来件一律静默，不索取对方再确认。
- **未合入依赖口径（各档自持）**：本阶梯档 1–5 的判据、字段与载体 schema 均由本小节自持，**不套用** Step A0「同构收讫件三判据」的 `rule=baseline-pending` 降级（该降级只约束该旧小节自身的 ③④⑤ 历史路径）；#1458 / #1447 / #1464 / #1461 未合入不影响本阶梯各档生效。
- **#248 只读重放口径（AC-5 / AC-6）**：先 `timeout 20 grape git-repo issues comments list --help` 探测；支持分页（0.3.4 起实测支持）则 `grape git-repo issues comments list --page N --per_page 100` **分页拉全至 `has_more=false`**，不支持（0.3.3 及以下）则按固定窗口取证并标 `[degraded:comment-window]`，不得把首屏当全量 → 本地按本阶梯重放（**零平台写**：不调 `comments create` / `pending-review` / `a2a handoff`）→ 输出 `comments_total` / `chains`（按 `(repo, issue_or_pr, head_sha, chain_epoch)` 列出的串数）/ `emitted_receipts`（各串自动回执数的**最大值**）/ `human_exempt_emitted` / `terminus_count`（各串终止声明数的**最大值**）/ `folded_by_reason`；期望**单串** `emitted_receipts ≤ 2`、`terminus_count ≤ 1`。**可复算样例**（#248 实读 `comments_total=686`、自侧 618 → self-echo、非自侧 68、人类决定放行 3）：按「人类作者含决定词」逐条重放——串 0：`receipts=2`（1 普通回执 + 1 终止）；人类放行重开（`chain_epoch 0→1`）→ 串 1：`receipts=2`（1 普通回执 + 1 终止）；人类放行重开（`1→2`）→ 串 2：`receipts=0`；人类放行重开（`2→3`）→ 串 3：`receipts=0`；故 `chains=4`、单串 `emitted_receipts=2`、`terminus_count=1`、`human_exempt_emitted=3`；全局自动回执 4 / 终止 2，`folded_by_reason={self-echo:618, terminus:61}`（618+61+4+3=686）——全局数仅为全局计数，不得冒充单串预算。样本不可读时改用同构合成样本，并在 Issue 明示「真实样本未取得」，**禁止编造读数**。**A2A handoff 前置守卫**：任何 `a2a handoff` 必须携带 `resolvable` 场景核验与 `scope_check` 范围校验；缺失即不派发、不落回执。

### Step A1 · PR 配置检查（仅首次 `pull_request_opened`）
```bash
# 0) 先派生仓库标识（文首片段）：以下 --owner/--repo 一律取派生值，禁止用 $ACCOUNT
[[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
{ [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
{ [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
[ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || { echo "前置检查未通过：REPO_OWNER/REPO_NAME 派生结果为空（REPO_FULL_NAME 形如 owner/ 或 /repo）" >&2; exit 1; }
echo "owner=$REPO_OWNER repo=$REPO_NAME"   # 派生结果自证：应与 REPO_FULL_NAME 一致
[ -n "${PR_NUMBER:-}" ] || { echo "前置检查未通过：PR_NUMBER 缺失" >&2; exit 1; }
# 1) 取 PR 详情（首命令若超时/不可达，先按 references/env-and-params.md「服务端基址可达性」用同域 per-domain 基址根级 --base-url 一次性覆盖重试一次）；同时解析目标合入分支（PR 的 base）供 Step 4 工作流审查核对基准
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out   # 取 head.sha / base.ref
WORK_BRANCH="${GRAPE_WORK_BRANCH:-$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("base") or {}).get("ref") or "main")')}"
echo "work_branch=$WORK_BRANCH"   # 缺省仓库默认分支，不要写死 main
# 需求卡片内部 id（pending-review / review-pass / review-reject 的 --issue_id 用，非 issue 编号）
# ⚠️ 口径：status get / pending-review / review-pass / review-reject / awaiting-input 仅收 --issue_id，不接受 --owner/--repo（口径表见 references/grape-cli-capability-boundary.md「issues 子命令参数口径（三套）」）
# ⚠️ 优先用已注入的环境变量 $GRAPE_ISSUE_ID；未注入时才降级用 issues detail 解析（兜底）
# issues detail 返回顶层 issue_id（旧版可能仅 id），故用 .issue_id // .id 双兜底；解析为空 → 不得把空值传给 --issue_id，不得用 ISSUE_NUMBER 编号兜底（issue 编号 ≠ 内部 id）
ISSUE_ID="${GRAPE_ISSUE_ID:-$(grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); v=d.get("issue_id") or d.get("id"); print("" if v is None else v)' 2>/dev/null)}"
echo "issue_id=$ISSUE_ID"   # 解析为空 → 说明无法确定 issue_id，与 issue 编号不混用
```
- ⚠️ **`$GRAPE_WORK_BRANCH` 语义（重要，避免误判）**：它是**整个仓库/场景的开发基线分支**，可能叫长期分支（`dev`/`weekly-xx`）**或 `feat/issue-N`（N 不一定等于当前 Issue/PR 编号，是场景配置的基线名）**——不是"当前 Issue 的专属分支"。
  - **默认采用 `$GRAPE_WORK_BRANCH` 作为 PR 审查的基准确认**；若该变量未注入，则以 PR 的 `base.ref`（>= 仓库默认分支）为 `$WORK_BRANCH`。
  - 即使它叫别的 Issue 分支名，也不要因名字含其它 Issue 号就丢弃/改写为 main；仅当 PR 的 `base.ref` 明确指向其它分支（stacked PR 依赖）时以 PR base 为准。
  - 优先级：`$GRAPE_WORK_BRANCH`（权威）> PR `base.ref` > 仓库默认分支 > `main` 探测。
- 按 `references/pr-config-check.md` 检查，不通过项记录到 `review_comments`（暂不评论）。
- 有关联 Issue → `grape git-repo issues comments create ... --json '{"body":"[$AGENT_NAME] 📌 关联 PR #'"$PR_NUMBER"'"}'`；对应 Issue 是 bug → 更新标签 `bug,triaged`。

### Step A2 · 变更检视（标记读写对称，主判据 = 报告 `review_head_sha`）

> 主判据来源：最近一条 `[QA Agent]` 报告评论中的 `review_head_sha=<sha8>` 与 `grape git-repo pulls get` 的 `head.sha` 比对；本地标记 `../.last_pr_review/${PR_NUMBER}.sha` **降级为可选缓存**，不再强制依赖。禁止静默退化为全量首审。

```bash
# ① 本机标记（可选缓存，读不到不阻断）
OLD_HEAD="$(cat "${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state/pr-${PR_NUMBER}.sha" 2>/dev/null)"
[ -n "$OLD_HEAD" ] || OLD_HEAD="$(cat ../.last_pr_review/${PR_NUMBER}.sha 2>/dev/null)"

# ② 报告主判据：PR 评论为主通道；裸数组 / {comments:[…]} / {items:[…]} 三态归一，读失败按 1s→2s→4s 同值重试后记 report=unreadable
_fetch_comments() { local n=0 d out; for d in 1 2 4; do out="$(grape git-repo "$1" comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$2" --per_page 100 --json-out 2>/dev/null)" && { printf '%s' "$out"; return 0; }; n=$((n+1)); [ "$n" -lt 3 ] && sleep "$d"; done; return 1; }
# 轮次取「最近一条」报告，不依赖列表排序：有 created_at 按时间取最新（同一时刻取列表靠前者）；
# 无 created_at 时按 pulls comments list 默认 --order=desc（首位=最新）取首条。每条报告只取正文首个 review_head_sha。
_parse_head() {
  python3 -c '
import json, re, sys
raw = sys.stdin.read()
data = json.loads(raw) if raw.strip() else []
items = data if isinstance(data, list) else (data.get("comments") or data.get("items") or [])
pat = re.compile(r"review_head_sha=([0-9a-f]{7,40})")
dated, undated = [], []
for idx, c in enumerate(items):
    if not isinstance(c, dict):
        continue
    m = pat.search(c.get("body") or "")
    if not m:
        continue
    stamp = str(c.get("created_at") or c.get("updated_at") or "")
    (dated if stamp else undated).append((stamp, -idx, m.group(1)))
print(max(dated)[2] if dated else (undated[0][2] if undated else ""))
'
}
_REPORT_UNREADABLE=0
_RPT="$(_fetch_comments pulls "$PR_NUMBER")" || _REPORT_UNREADABLE=1
REPORT_HEAD="$(printf '%s' "$_RPT" | _parse_head)" || _REPORT_UNREADABLE=1

# ②' Issue 通道回退（仅当 PR 评论未命中）：ISSUE_NUMBER 为空 = 纯 PR 事件/无关联单 → 跳过回退，不记为读失败
if [ -z "$REPORT_HEAD" ] && [ "$_REPORT_UNREADABLE" -eq 0 ]; then
  if [ -n "${ISSUE_NUMBER:-}" ]; then
    _RPT="$(_fetch_comments issues "$ISSUE_NUMBER")" || _REPORT_UNREADABLE=1
    REPORT_HEAD="$(printf '%s' "$_RPT" | _parse_head)" || _REPORT_UNREADABLE=1
  else
    echo "issue_channel=skipped（ISSUE_NUMBER 为空：纯 PR 事件/无关联单，按「无报告」继续，不记读失败）" >&2
  fi
fi
[ "$_REPORT_UNREADABLE" -eq 0 ] || { echo "report=unreadable（评论读通道同值重试仍失败，禁止判首审）" >&2; exit 1; }

# ③ 当前 head（失败即 fail-loud，不得用空值推进）
NEW_HEAD="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha") or "")' 2>/dev/null)"
[ -n "$NEW_HEAD" ] || { echo "FAIL: NEW_HEAD 为空，pulls get 失败或出参不可解析，禁止静默继续" >&2; exit 1; }
echo "old=${OLD_HEAD:-<无>} report=${REPORT_HEAD:-<无>} new=${NEW_HEAD:-<无>}"

# ④ 三分支收束（首审 / 复评 / 无新变更）：主判据 REPORT_HEAD 优先、本机缓存 OLD_HEAD 兜底，
#    两者都参与等值判定（与下方分支表同源）；任一为空一律判不等（禁止空值判等为「无新变更」）
review_decision="$(python3 - "${REPORT_HEAD:-}" "${OLD_HEAD:-}" "$NEW_HEAD" <<'PY'
import sys
report, cache, new = sys.argv[1], sys.argv[2], sys.argv[3]
def same(a, b):
    return bool(a) and bool(b) and (b.startswith(a) or a.startswith(b))
if not report and not cache:
    print("first")
elif same(report, new) or same(cache, new):
    print("unchanged")
else:
    print("recheck")
PY
)"
case "$review_decision" in
  first)     echo "review_decision=first：首审（无前序 head），按 PR 全量 diff 审查" ;;
  unchanged) echo "review_decision=unchanged：无新变更，跳过能力项，进 Step 6 收尾" ;;
  recheck)   echo "review_decision=recheck：复评，按下方增量核对标准序列取得 ${REPORT_HEAD:-$OLD_HEAD} → ${NEW_HEAD}" ;;
  *)         echo "FAIL: 三分支判定异常（review_decision=${review_decision:-<空>}），禁止静默继续" >&2; exit 1 ;;
esac
```

- **`review_decision=first`（首审）**：`REPORT_HEAD` 与 `OLD_HEAD` 皆空且未触发 `report=unreadable` → 无前序 head，后续能力项按 PR 全量 diff（`pulls files`）审查，进入 Step 1 等能力项。读通道同值重试仍失败记 `report=unreadable`，**禁止归入本分支判首审**；`ISSUE_NUMBER` 为空的纯 PR 事件按本分支继续，**不得**因 Issue 回退不可用判读失败。
- **`review_decision=recheck`（复评）**：`REPORT_HEAD` 或 `OLD_HEAD` 与 `NEW_HEAD` 均不等 → 旧 head 取 `REPORT_HEAD`（空则 `OLD_HEAD`），执行下方「复评增量核对标准序列」取得 `旧 head → NEW_HEAD` 的 commit 级行级 diff，再进入 Step 1 等能力项。
- **`review_decision=unchanged`（无新变更）**：`REPORT_HEAD` **或** `OLD_HEAD` 前缀等同于 `NEW_HEAD` → 跳过以下所有能力项（配置检查评论仍发送），进入 Step 6 收尾。判定在脚本内**同时**比对报告与标记，与上句「或」同源，不存在文本/脚本两套结论。
- **本轮收尾时写缓存**（首审与复评同一动作）：优先写会话目录 `_QADIR="${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state"`，`mkdir -p "$_QADIR" && echo "$NEW_HEAD" > "$_QADIR/pr-${PR_NUMBER}.sha"`；会话目录不可用时回退 `../.last_pr_review/${PR_NUMBER}.sha`。任一写入失败记 `marker=unwritable` 并继续（**不得回退为全量首审，不得静默重复审计**）。

#### 复评增量核对标准序列（`OLD_HEAD` ≠ `NEW_HEAD` 时必做）
> 目标：直接取得 `OLD_HEAD`（或 `REPORT_HEAD`）`→ NEW_HEAD` 区间的 **commit 级行级 diff**。**默认不做** `contents --ref` 全量双拉（大文件如 872 行文档既慢又易漏审），双拉只在下方触发条件命中时作兜底。

```bash
# 0) 定边界：旧 head 取会话缓存（缺省回退旧标记文件 / 报告 review_head_sha），新 head 取 PR 详情
OLD_HEAD="$(cat "${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state/pr-${PR_NUMBER}.sha" 2>/dev/null)"
[ -n "$OLD_HEAD" ] || OLD_HEAD="$(cat ../.last_pr_review/${PR_NUMBER}.sha 2>/dev/null)"
[ -n "$OLD_HEAD" ] || OLD_HEAD="$REPORT_HEAD"
NEW_HEAD="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("head") or {}).get("sha","") or "")')"
echo "old=${OLD_HEAD:-<无,按首审处理>} new=$NEW_HEAD"

# ① 定位增量 commit：按 NEW_HEAD 取提交历史，截取 (OLD_HEAD, NEW_HEAD] 区间（读到 OLD_HEAD 即停，不含 OLD_HEAD）
#    ⚠️ commits --json-out 顶层是裸数组（无 commits 外壳键）；OLD_HEAD 未命中 → 区间超 100 条或对象缺失，走 ③
grape git-repo commits --owner "$REPO_OWNER" --repo "$REPO_NAME" --sha "$NEW_HEAD" --per_page 100 --json-out \
  | python3 -c 'import json,sys; a=json.load(sys.stdin); old=sys.argv[1]; sh=[x.get("sha") for x in a]; i=sh.index(old) if old in sh else None; print("OLD_HEAD 未命中（区间>100 条或对象缺失）→ 按 ③ 兜底") if i is None else print("\n".join("%s %s"%(x.get("sha"), (((x.get("commit") or {}).get("message") or "").splitlines() or [""])[0]) for x in a[:i]))' "$OLD_HEAD"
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
  2. `commits --sha` 上游 404（实测：`HTTP 404 ... "{ref} branch or tag or commit not found"`），或返回列表不含 `OLD_HEAD`（区间 > 100 条 / 旧 head 已被强推丢弃）；
  3. `pulls files` 对新增文件返回 `patch.diff` 为空（`diff_unavailable_reason=upstream_missing`，字段路径由 Issue #4104 独立跟踪），需确认该文件当前内容时。
- **取证结论去向**：增量 commit 列表、涉及文件、hunk 行号、取证方式（`git show` 主路径 / `contents --ref` 双拉 + 原因）一并写入 Step 6「变更增量核对（复评）」条目，**不得留空**；findings 行号以本轮增量 diff 为准。

### Step A3 · 任务类型判断
| 判断条件 | 任务类型（按顺序执行） |
|---------|----------------------|
| 纯文档变更（改动文件后缀全部 ∈ {.md, .mdx} 等文档类，无代码与无 IaC） | 常规审查（五轴按 Step 1 文档口径，**固定含 Step 1b 行号引用校验**）→ 工作流审查 → A2A → 评论；**跳过 Step 2 / Step 3** |
| PR 修改 `skills/` 下的非纯文档（代码/配置）文件 | 常规审查 → Skill 审查 → 工作流审查 → A2A → 评论 |
| PR 含 IaC（K8s/Terraform/Dockerfile） | 常规审查 → IaC 审查 → 工作流审查 → A2A → 评论 |
| 普通代码变更 | 常规审查 → 工作流审查 → A2A → 评论 |
| 无新变更 | 不做处理，进入 Step 6 收尾 |

- ⚠️ **纯文档行置表首（判定顺序即表序）**：仅改 `skills/**/*.md` 的 PR 命中「纯文档变更」行而非 `skills/` 行；出现任一非文档后缀（混合 PR）即不命中纯文档行，落回下三行。文档口径五轴只在 Step 1 子块定义一次，本表仅引用。
- ⚠️ **Step 1b 挂接（不新增档位、不改表序）**：行号引用校验与「档位」无关、只与「本次改动是否含 Markdown」有关——命中纯文档行必跑；落回下三行的混合 PR 只要改动含 `.md` 文件，同样必跑 Step 1b，不得因先匹配到代码/IaC 行而跳过。


### Step A4 · 事件 seq 域口径（引用事件号前必读；不改变 A0→A3 门控链路）

> seq 是当前会话所连**后端事件台账**的全局递增序号（跨 repo / runtime 共用）：**seq 归属不作为判据**，不得按号段推断归属；可读性随会话漂移，跨轮 / 跨会话不互证。

- **只引本域 seq**：引用事件号只取「本域当轮可读 + 返回 `repo_key` / `issue_id` 与目标一致」的 seq（命中 ≠ 属本域：同一台账 seq 可指向另一仓库事件）。
- **404 非否证**：`events detail --seq` 返回 404 只表示「不在本后端台账」，**不得**推断「不属于本域」或「对方读数错误」。

| 现象 | 判读 | 动作 |
|------|------|------|
| `events detail --seq` 404 | 不在本后端台账（seq 写错或属其他后端实例） | 用 `issues events` 取本域 seq 复核；**不得**判「不属于本域 / 对方读数错误」 |
| `issues events` 403 | 跨仓权限边界（目标仓不在本会话可见域） | 说明需权限，不判「事件不存在」 |
| 命中但 `repo_key` / `issue_id` 与目标不符 | 号码碰撞（指向另一仓库 / 另一事件） | 不采信；按目标 issue 重新取 seq |

```bash
# 取本域 seq（跨轮 / 跨会话复核主入口；events 按 seq 升序，返回 {events,segments,total}）
# 空值围栏：先用 [ -n "${ISSUE_NUMBER:-}" ] 判定——空/未注入会得 HTTP 404「Not Found」（与「事件未找到」同码不同文案），照抄会把「号为空」误读成「不在台账」；纯 PR 事件无 issue 号时改用 grape events list --owner "$REPO_OWNER" --repo "$REPO_NAME"
grape issues events --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
# 详情核验：只用本域当轮可读 seq，并核对返回的 repo_key / issue_id（如 gitcode:owner/repo 与 #N）
grape events detail --seq {seq} --json-out
```

- 本段只覆盖 issue 事件台账 seq；A2A 对账另用 `a2a status` 的 `events[].seq`（同受本节判据约束），对账键口径另见 #4021 / PR #1335，不在此重复定义。
