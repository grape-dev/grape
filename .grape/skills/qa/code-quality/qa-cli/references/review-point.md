> 说明：本文件自 `references/qa-runbook.md` Step 6b 原文逐字迁出（主干保留 8 行触发条件与索引）。
> A2A 交办前置门：执行 `a2a handoff` 前须校验目标场景节点 `resolvable == true` 且 `scope_check.ok == true`（口径同 runbook Step 5），不满足则阻断、不发起交办。

### Step 6b · 审核点（pending_review）：审查通过分支**必做**（除非已合入/无需拍板）
> ⚠️ **审查通过 = 交付决策点**。凡是审查通过且 PR **未合入**、需用户确认是否合入的，**必须用 `pending-review` 显式置审核点**（飞书触达用户拍板）；**禁止在评论里只写"可合入/建议维护者确认"就直接收尾**——无审核点则用户无触达、状态不一致。
> 例外（可不置 pending-review）：PR 已合入、**无 PR 任务（`a2a_event` 且 Step A0 判空命中：无 PR 可合入、无拍板对象）**、**待验证（环境缺失）分支（无拍板对象 / 未形成合入决策）**、或纯上报无需用户拍板（如配置检查跳过）。无 PR 任务与待验证（环境缺失）场景**显式不适用本步**：不调 `pending-review`/`review-pass`/`review-reject`，直接 Step 7 收尾并记 `location=issue#$ISSUE_NUMBER`（待验证分支 `next_step=reply_comment`）。需用户补充信息才走 `awaiting-input`（非拍板）。
> ⚠️ **顺序：置点必须排在 Step 6/6c 全部评论之后，并回指 Step 6「发评论后必做『任务态复核』」**——发评论会把 Issue 打回 `active`，所以**每轮都必须先发完全部评论（Step 6/6c）、按 Step 6 复核 `status`、再置 `pending-review`**；不要因「上一次已置点」跳过本步（上一次的点已被本轮评论打回 `active`）。置点后按下方「置点后复核」确认回到 `pending_review`。

```bash
# ⚠️ 下面三条（pending-review / review-pass / review-reject）仅收 --issue_id，不接受 --owner/--repo（口径表见 references/grape-cli-capability-boundary.md「issues 子命令参数口径（三套）」）
# ⓪ 置点前只读回读门（幂等跳过）：先 status get 一次；review_status=pending_review 且 review_point.references 逐字等于 issue#{编号} · PR #{编号} → gate=skip，① 整条不调
GATE="$(grape issues status get --issue_id "$ISSUE_ID" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); rp=d.get("review_point") or {}; print("skip" if d.get("review_status")=="pending_review" and (rp.get("references") or "")=="issue#%s · PR #%s"%(sys.argv[1],sys.argv[2]) else "place")' "$ISSUE_NUMBER" "$PR_NUMBER")"; if [ "$GATE" = skip ]; then echo "gate=skip references=issue#$ISSUE_NUMBER · PR #$PR_NUMBER"; else
# ① 置审核点（review_points=审查结论；references 固定 issue#编号 · PR #编号；pr_number 显式填整数；changed=服务端持久化记录是否变化，是否置上以②回读 status 为准）
grape issues pending-review --issue_id "$ISSUE_ID" \
  --json '{"pr_number":'"${PR_NUMBER:-0}"',"review_points":"PR #'"$PR_NUMBER"' 审查通过（{结论摘要}），请确认是否合入","references":"issue#'"$ISSUE_NUMBER"' · PR #'"$PR_NUMBER"'"}' --json-out
fi
grape issues status get --issue_id "$ISSUE_ID" --json-out   # ② 回读核验（只读，置点/跳过后必做；不得用「重复 pending-review 看 changed」替代回读）
# 期望 200：{"id":19008,"status":"pending_review","review_point":{"references":"issue#4410 · PR #N"},"review_status":"pending_review"}
```
- **`changed` 字段语义（服务端判定口径）**：`issues pending-review` 返回的 `changed` 表示**服务端持久化记录是否发生变化**——判定面是「状态 / `review_points` / `references` / 正文」四项，任一有差异即记为变化。它**不是**「写入成功」标志，**也不是**「状态迁移」标志。

  | 场景 | 持久化记录 | 期望返回 |
  | --- | --- | --- |
  | 同态复置、`review_points`/`references` 文案**不同** / **完全相同** | 记录内容被改写 / 记录无差异 | `changed: true` / `changed: false` |

  - 误读反例①：`changed:false` **≠ 没置上**——同文案复置是幂等命中，点仍在，唯一判据是②回读的 `status`（`pending_review` 即已置上）；误读反例②：`changed:true` **≠ 状态迁移**——只说明持久化记录被改写，是否迁移同样只看②回读的 `status`。
- **审核点/结果端点「命令面 + body 必给字段 + 取值域」表（单源；四条命令均仅收 `--issue_id`，不接受 `--owner`/`--repo`）**：body 字段在契约快照里均列为可选，下表「必给」= 服务端语义必给（缺项易 4xx 且无详情，见 #10810）；下方既有样例载荷保留，可直接照抄：

  | 命令 | 命令面（照抄） | body 必给字段 | 取值域 / 语义 |
  |---|---|---|---|
  | `pending-review` | `grape issues pending-review --issue_id "$ISSUE_ID" --json '{"pr_number":${PR_NUMBER},"review_points":"…","references":"issue#{issue_number} · PR #{n}"}'` | `review_points`（审查结论）、`references`（`issue#{issue_number} · PR #{n}`，固定串）、`pr_number`（整数，与 `references` 同源） | 置点成功 = `issues status get` 回读 `status=pending_review`（不以 `changed` 为判据）；置点前先过 ⓪ 只读回读门（`review_status=pending_review` 且 `review_point.references` 逐字等于同一串 → `gate=skip`，不重复置点）；`changed` 仅表示服务端持久化记录是否变化（见上方「`changed` 字段语义」） |
  | `review-pass` | `grape issues review-pass --issue_id "$ISSUE_ID" --json '{"target":"done","evidence":"…"}'` | `target`、`evidence`（确认来源，如 `用户确认合入（评论 {id}）`）、可选 `pr_number` | `target ∈ {done, processing}`；**仅 `pending_review` 态有效**；`done` = 终态化（须再 `pulls merge` + A2A sre）、`processing` = 继续下一环节；是否终态/已退出以回读 `status` 为准（`changed:false` 只表示持久化记录与上次相同、不等于没有生效） |
  | `review-reject` | `grape issues review-reject --issue_id "$ISSUE_ID" --json '{"target":"processing","reason":"…"}'` | `target`、`reason`（打回要点） | `target ∈ {processing}`；打回重做 / 转澄清 |
  | `awaiting-input` | `grape issues awaiting-input --issue_id "$ISSUE_ID" --json '{"issue_number":"…","questions":"…","reason":"…"}'` | `issue_number`、`questions`（待补信息清单）、`reason` | 非拍板（补信息）→ `status=awaiting_input`；**作用域 = `session (tk_) only`**（`grape issues awaiting-input --help` 实列：`Token scope: session (tk_) only; API key / JWT → 403`，0.3.4 实测）——与 `issues clarify`（开发者回复，`session (tk_) → 403; use GRAPE_API_TOKEN / Web JWT`）**方向相反**，不要混用两者归因：qa 持会话 token 即可直接调用；返 403 只说明当前凭据不是会话 token（`grape_`/JWT 域），**不换 token 重试、不改地址试错**，降级为 Issue 评论追问 + `next_step=reply_comment`（口径见 `qa-troubleshooting.md`） |

  - 任务态 `status` 取值域：`pending_review` / `active` / `done` / `cancelled`（`issues status get --issue_id` 读顶层 `status`）；`next_step` 取值域 `done` / `reply_comment` / `a2a_{agent}`（Step 7 同源，不另立）。
- **参数面边界（与其余 issues 子命令不同）**：本命令**仅接受 `--issue_id`（+可选 `--json-out`）**，**不接受** `--owner` / `--repo`（issue_id 全局唯一，无仓库参数）。混传即报 `Error: No such option '--owner'`——属**参数错误**，不是权限不足也不是网络问题，**不要**改试 `--repo` / `--number`，也不要转 curl。
- **`$ISSUE_ID` 来源**：Step A1 已解析（优先 `$GRAPE_ISSUE_ID`；未注入时 `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("issue_id",""))'`）。它是**需求卡片内部 id**（如 19008），**不是** `$ISSUE_NUMBER`（如 4410）；两者混用直接 404。
- **命令存在性判定（防空判，硬约束）**：凡得出「无该读命令 / No such command」结论前，**必须先 `grape refresh`**，再以 `grape commands issues`（应出现 `issues status get`，接口 `GET /api/issues/{issue_id}/status`）或契约快照 `tools/contract/grape_cli_contract.json` 的 `commands` 键为准；确需 live 参数/字段细节才 `timeout 20 grape issues status get --help`，`rc=124` 或空输出立即降级、不重试（见「命令发现降级」）。契约缓存过期造成的缺席**不得**作为命令不存在的证据，**不得**据此改走「重复 `pending-review` 反推 changed」。
- **回读字段口径**：实测 grape 0.3.4 / 契约 v2.3.0a1 返回 `id / status / repo_key / issue_number / title / completed_reason / completed_at / stage / review_point{status,references} / review_status`——**含 `status` 与 `review_status`（⓪ 置点前只读回读门的判据来源），不含 `task_status`**。需要 `task_status` 时取 `grape issues detail`，不因该接口缺字段误判为调用失败。
- **短路分支（先于下方「用户评论续接」三分支判定）：`IS_AGENT_AUTHOR=1`（Agent 作者）且 `MANUAL_DIRECTIVE=0`（无人工指令）→ 只读状态核对，不重走审查链**（Step A0 判定表第 3 行命中时必走）：
  ```bash
  grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out   # ① task_status（=pending_review 即审核点仍在，只读）+ stage
  grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out    # ② head.sha / state / merged
  ```
  - **只读四不**：不发新审查报告、不发 `pulls comments create` 报告、**不重复置 `pending_review`（跳过下方①）**、不发起 A2A；同时**不刷新** `.last_pr_review/${PR_NUMBER}.sha`（head 未变，标记保持上一轮值）；读回仍 `pending_review` → 至多发一条幂等提示后直接 Step 7 收尾；PR 已 merged → **先过本步末尾「合入内容核验」**（核验合入 head 是否即本轮复审 head；`equal`/`equal(advanced)` 才继续）：一致则按幂等条款补一次 `grape a2a handoff`（`agent=sre`，payload 同下方「用户同意合入」）；`mismatch`/`unverified` 一律**不交办 sre**、按该节出口上报，再 Step 7（无待拍板）；审核点已丢失（`task_status` 非 `pending_review`）才允许补置**一次**（`issues pending-review --issue_id "$ISSUE_ID"`，幂等命中（`changed:false` 表示持久化记录与上次相同、不等于没有置上）；是否置上以回读 `status` 为准）。
  - **幂等提示至多 1 条、正文带头部标记 `[qa-awaiting-human] PR #N`（可与 Spec/反馈里仅提及标记名的评论区分）**：发前先查重（`grape git-repo issues comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | grep -c "\[qa-awaiting-human\] PR #$PR_NUMBER"`），命中即 **0 追加**；未命中才发一条、显式写明等待人工确认合入/驳回：
    ```bash
    grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" \
      --json "{\"body\":\"[$AGENT_NAME] [qa-awaiting-human] PR #$PR_NUMBER 审查结论已给出，等待人工确认合入/驳回；本轮仅做只读状态核对，不重复复核、不再置审核点。\"}" --json-out
    ```
- **用户评论续接**（平台恢复 processing 后，下一轮 qa 事件按用户回复判定）：
  - 用户同意合入/完成 → `review-pass target=done` **并处理 PR 合入 + A2A 通知 sre**（仅最终合入决策；⚠️ **合入成功后必须 A2A 交办 sre，否则 SRE Agent 收不到后续部署/发布任务**）：
    ```bash
    # ① 标记审核通过（仅 pending_review 态有效）
    grape issues review-pass --issue_id "$ISSUE_ID" --json '{"target":"done","evidence":"用户确认合入（评论 {id}）"}' --json-out
    # ② 合入 PR（走 grape git-repo 合入流程；合并后在 Issue/PR 评论告知）
    grape git-repo pulls merge --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
    # ③ 合入成功 → 先登记 QA 结论（verdict=pass，否则 handoff 报 qa_verdict_inconclusive）再 A2A 通知 sre agent（否则 SRE 收不到后续部署/发布任务）
    grape issues qa-conclusion --issue_id "$ISSUE_ID" --json '{"verdict":"pass","pr_number":0,"reason":"PR 审查通过并已合入"}' --json-out
    grape a2a handoff --json '{"agent":"sre","payload":{"repository":"'"$REPO_FULL_NAME"'","account":"'"$ACCOUNT"'","issue_number":"'"$ISSUE_NUMBER"'","pr_number":0,"context":"PR #'"${PR_NUMBER:-0}"' 审查通过，用户确认合入且 PR 已合入。请执行部署/发布流程。"}}' --json-out   # pr_number 固定 0，PR 编号只写 context（非空值实测触发平台 KeyError('payload')）
    ```
    - 若 `pulls merge` 失败（如 409 不可合并/冲突）→ 评论说明不可合入原因，不强行合并，**不 A2A sre**。
  - 用户同意继续下一环节（非最终合入）→ `review-pass target=processing`：
    ```bash
    grape issues review-pass --issue_id "$ISSUE_ID" --json '{"target":"processing","evidence":"用户确认（评论 {id}）"}' --json-out
    ```
  - 用户要求修改/打回 → `review-reject`（打回重做或转澄清）：
    ```bash
    grape issues review-reject --issue_id "$ISSUE_ID" --json '{"target":"processing","reason":"用户要求修改：{要点}"}' --json-out
    ```
- ⚠️ `pending-review` 不终态化（与任务周期正交）——**本轮仍走 Step 7 `tasks complete` 收尾**；`review-pass target=done` 才置 completed，**且需显式执行 `grape git-repo pulls merge` 合入 PR + A2A 通知 sre agent**（合入成功 + A2A sre 才算最终交付闭环）。
- ⚠️ 用户 `confirm-done`/`cancel` 是最高权威，Agent 判定不覆盖；`review-pass`/`review-reject` 仅在 `pending_review` 态有效（幂等，`changed:false` 表示持久化记录与上次相同、不等于没有置上；是否终态/已退出以回读 `status` 为准）。
- 需用户补充信息（非拍板）→ 用 `awaiting-input`（见 vod-runbook 澄清流程），不混用。

#### 合入内容核验（`state=merged` 必做：判定「合入的 head 是否即本轮复审 head、合入内容是否等于复审内容」）
> 两个入口同一口径（**只读比对**：不重发审查报告、不改写复审结论）：短路分支的已 `merged` 回读、「用户同意合入」分支 `pulls merge` 后的 `state=merged` 回读。`state=locked` 先按上方「pulls 端点错误分诊表」用 `merged_at` 交叉核对，再进本核算。唯一定义脚本：`scripts/verify_merge_content.sh`。
- **`REVIEW_HEAD` 三档取值**（脚本内赋值，三档全空即 `unverified`）：① 本轮 Step A2 的 `NEW_HEAD`；② 最近一条 `[QA Agent]` 报告的 `review_head_sha={sha7..40}`（PR 评论为主通道、Issue 评论回退，按 `created_at` 取最新）；③ `$_QADIR/pr-${PR_NUMBER}.sha` 或 `../.last_pr_review/${PR_NUMBER}.sha`（缓存，`_QADIR="${SESSION_DIR:-${TASK_TMPDIR:-$PWD}}/.qa_state"`）。比较一律**前缀对齐**（7–40 位十六进制；不足 7 位/非十六进制 → `unverified`，禁短前缀假命中）。
- **判据与判定域**（四级、前档命中即停）：① **head 对齐**＝PR `head.sha` 与 `REVIEW_HEAD` 前缀对齐 → `equal`（不再下落）；② **FF 判据**＝`base.sha == head.sha` → `equal`；③ **blob 判据**（仅 ①② 未命中时执行）＝以合入后目标分支 `base.ref` 为基准，逐文件比对 `pulls files` 的 `blob_id` 与 `contents --ref "$PR_BASE_REF"` 的 `sha`（新增/修改须相等、改名须新路径相等且旧路径不存在、删除须目标侧不存在）：全部一致但 ① 未命中 → `mismatch:head`（合入内容 = PR head，但 head 非复审 head），有差异 → `mismatch:blob`，取证失败 → `unverified`；④ **历史见证**（仅 `REVIEW_HEAD == PR_HEAD` 同源时启用）＝`commits --sha "$PR_BASE_REF"` 近 100 条窗口命中 `PR_HEAD` → `equal(advanced)`。判定域仅 `equal` / `equal(advanced)` / `mismatch:head` / `mismatch:blob` / `unverified`（缺字段/非法/取证失败落 `unverified`）。

```bash
bash skills/qa/code-quality/qa-cli/scripts/verify_merge_content.sh   # 输出 VERDICT=...（blocked:{明细}）；未合入输出 SKIP；读写口径含 timeout 20 + 429/抖动同值重试
```

- **出口二分（无第三种）**：
  - `equal` / `equal(advanced)` → 保持既有行为：先按 `grape issues qa-conclusion` 登记 QA 结论（`verdict=pass`，否则 handoff 报 `qa_verdict_inconclusive`），`sre` 尚无交办记录则补一次 `grape a2a handoff`（`agent=sre`，payload 同上方「用户同意合入」③，`pr_number` 固定 0）→ Step 7；
  - `mismatch:head` / `mismatch:blob` / `unverified` → **不 A2A sre**（未复审内容不进部署链）：在 Issue 追加评论（`location=issue#$ISSUE_NUMBER`）写明 `VERDICT`、`REVIEW_HEAD`、`PR_HEAD`、`PR_BASE_SHA` 与差异文件清单/缺失字段；Step 7 `result_text` 记「合入内容与复审内容不一致（或未取证），已阻断 sre 交办」；**仍不置 `pending-review`**（本分支无拍板对象）。
- **与既有幂等条款不冲突**：本核算只加一道**前置门**；命中 `equal` 后「sre 尚无交办记录则补一次 handoff」的幂等语义原样保留（已有交办记录不重复派发）。

