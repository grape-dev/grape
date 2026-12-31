# openspec-pr-reviewer 执行走查表（runbook）

> 目的：把 PR 双轨审查（开源合规 + 代码坏味道）的每一步固化，Agent 照着执行、不查 `--help` 探索。
> 环境变量直接使用：`$REPO_OWNER` / `$REPO_NAME` / `$REPO_FULL_NAME` / `$ISSUE_NUMBER` / `$PR_NUMBER` / `$GRAPE_ISSUE_ID` / `$GRAPE_SCENE_ID` / `$BOT_USERNAME`。
> ⚠️ Issue #528：PR 订阅场景（PR 无关联 Issue）`$ISSUE_NUMBER` **不注入**（服务端只注入纯数字编号），`$PR_NUMBER` 为纯数字 PR 号——涉及 Issue 的步骤（`issues detail` 等）跳过，结论改走 PR 评论回帖。
> **评论前缀硬规**：PR 审查报告 body 一律以 `[QA Agent]` 开头。
> ⚠️ **纯审查**：全程只读 + PR 评论发布；禁 git 写操作 / 合并 / 改文件。

### Step 0 · 前置 + 读任务上下文（必须最先）

```bash
grape tasks current --json-out
grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
grape events detail --seq {seq} --json-out        # 读前序 A2A payload，取 pr_number/context
grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out   # 场景节点核验（确认目标 agent 节点存在）
```

- `$PR_NUMBER` 未注入/非纯数字时，回落 `grape events detail --seq {seq}` payload（顶层 `pr_number` → `pull_request.number|iid` → `merge_request.number|iid` → `object_attributes.noteable_iid`（Note Hook on MR）→ `object_attributes.iid`（仅非 `note_hook_pr`）→ PR URL）；仍缺 → `grape git-repo pulls list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state open --json-out` 找待审 PR，无法确定 → 评论说明并收尾（next_step=reply_comment）。
- **先读两轨清单**：`references/openspec-checklist.md`（§0-§7 合规审查项唯一依据）+ `references/code-smells-checklist.md`（§CS1-§CS8 坏味道审查项唯一依据）。

### Step 1 · 拉取 PR 审查材料（必做，全只读）

> ⚠️ **增量边界（核心原则）**：审查对象 = **本 PR 引入的内容**——PR diff（pulls files）、本 PR 范围内的新增 commit（base..head）、新增文件全文。分支历史里早已存在、非本 PR 引入的问题（历史中文 commit、历史 author、既有内部文档、既有代码坏味道）**不属于本轮审查范围**，最多列入"遗留项跟踪"区（见 Step 3），不得计入本轮结论的"不符合/发现"。
> ⚠️ **材料双轨复用**：合规审查（`openspec-checklist.md`）与坏味道审查（`code-smells-checklist.md`）**共用同一份 PR 材料**（本节只拉一次），不重复拉取。

```bash
PR_JSON="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out)"   # 元信息 + head/base/sha
HEAD_SHA="$(echo "$PR_JSON" | python3 -c 'import json,sys;d=json.load(sys.stdin);print((d.get("data") or d)["head"]["sha"])')"
BASE_SHA="$(echo "$PR_JSON" | python3 -c 'import json,sys;d=json.load(sys.stdin);print((d.get("data") or d)["base"]["sha"])')"
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out     # 变更清单 + patch diff 全文
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out  # 已有评论（防重复报告 + 遗留项状态跟踪）

# 本 PR commit：以源分支 head 为区间起点拉取（首轮 --sha "$HEAD_SHA"），逐页按 base sha 截断
# 每页首行输出状态：reached_base / merge / bottom / fallback / next（下一页续拉起点 sha）
PER_PAGE=100
PAGE_SHA="$HEAD_SHA"
SKIP_SHA=""
grape git-repo commits --owner "$REPO_OWNER" --repo "$REPO_NAME" --sha "$PAGE_SHA" --per_page "$PER_PAGE" --json-out | \
  python3 -c '
import json, subprocess, sys
base, skip, head, per_page = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
payload = json.load(sys.stdin)
page = payload.get("data", payload) if isinstance(payload, dict) else payload
full = len(page) >= per_page      # 去重前取页长：满页才可能有下一页
if skip and page and page[0]["sha"] == skip:
    page = page[1:]              # --sha 是闭区间起点，续拉会把上一页末条重出
hit = any(c["sha"] == base for c in page)
considered = page[:next(i for i, c in enumerate(page) if c["sha"] == base)] if hit else page
merge = any(len(c.get("parents") or []) > 1 for c in considered)
rows = []
fallback = ""
if merge:
    # 日期序不是拓扑序，遇到 base 即停会漏掉排在 base 之后的 side-branch commit；
    # 含 merge 的区间改用只读 git log base..head，本地无对象则显式标 unavailable。
    proc = subprocess.run(["git", "log", "--format=%H%x09%s", "%s..%s" % (base, head)],
                          capture_output=True, text=True)
    if proc.returncode == 0:
        fallback = "readonly_git"
        rows = [(parts[0][:12], parts[1][:100])
                for line in proc.stdout.splitlines() if "\t" in line
                for parts in [line.split("\t", 1)]]
    else:
        fallback = "unavailable"
else:
    for c in page:
        if c["sha"] == base:
            break
        rows.append((c["sha"][:12], (c.get("commit") or {}).get("message", "").splitlines()[0][:100]))
bottom = (not merge) and (not hit) and (not full or not page or not page[-1].get("parents"))
next_sha = "" if (hit or merge or bottom or not page) else page[-1]["sha"]
print("reached_base=%s merge=%s bottom=%s fallback=%s next=%s" % (hit, merge, bottom, fallback, next_sha))
for sha, msg in rows:
    print(sha, msg)
' "$BASE_SHA" "$SKIP_SHA" "$HEAD_SHA" "$PER_PAGE"
```

> ⚠️ **命令口径**：`commits` 的 `--sha` 已支持按 ref（分支 / 标签 / commit sha）拉取，拉取起点一律用 `pulls get` 的 `head.sha`。不传 `--sha` 拉到的是仓库默认分支历史，PR 源分支的 commit 不在其中——按区间过滤必然为空，`git-repo pulls commits` 也不存在（勿调用，会报未知命令）。
>
> - **区间起点与截断（祖先关系，不以日期序「遇到 `base.sha` 即停」作包含判定）**：返回顺序是提交日期序而不是拓扑序，含 merge 的区间里 side-branch commit 的提交日期可早于 `base.sha`、在列表里排在 `base.sha` 之后——遇到 `base.sha` 即停会把它们静默截掉，而状态行仍显示命中。线性历史（截至 `base.sha` 的页内无 merge）才按 `base.sha` 截断；页内任一 commit 有多个 `parents`（merge）→ `merge=true`，改用只读 `git log base..head` 取完整区间（`fallback=readonly_git`），本地无对象则 `fallback=unavailable` 并标「需人工复核」，不得把截断结果当完整区间。`per_page` 上限 100（超出上游 422），脚本由 `PER_PAGE` 单一变量传入。
> - **分页续拉**：`--sha` 是闭区间起点，用上一页末条 sha 续拉时该 commit 会被重出一次——脚本按 `$SKIP_SHA` 跳过与续拉起点同 sha 的首条。仅当状态行 `reached_base=false` 且 `merge=false` 且 `bottom=false` 时，把 `next=` 同时赋给 `$PAGE_SHA` 与 `$SKIP_SHA` 再拉一页；区间已命中、转兜底或到底时 `next=` 为空，不再续拉。
> - **「到底」判据（`base.sha` 非 head 祖先）**：`bottom=true`——本页去重前不足 `per_page`，或本页末条无 `parents`（已回溯到源分支根）——仍未命中 `base.sha`，说明目标分支在分枝后前进、`base.sha` 不是 head 的祖先：停止回溯，区间终点改用分枝点，由「只读兜底边界」声明的只读 `git log` / `git merge-base` 取；无法确定时把已确认段作为本 PR 范围，并在报告「本轮增量」注明区间终点未解析（需人工复核）。
> - **只读兜底边界（唯一许可集）**：仅在下列情形回退本地只读 `git log base..head` / `git merge-base`——`pulls get` 缺 `head.sha`/`base.sha`；`--sha` 返回 404（ref 未发布/上游异常）；分页续拉 `bottom=true` 仍未命中 `base.sha`（`base.sha` 非 head 祖先，见「到底」判据）；页内出现多 `parents` 的 merge（日期序不可按线性截断，见区间截断条款）。只在当前检出已含所需对象时使用，不 checkout、不 fetch、不写库；本地不具备对象则标「需人工复核」，不得据此判「不符合」。变更对象仍以 `pulls files` 为准，兜底失败不影响 diff 审查。

- 新增文件需要全文核查时：`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "{path}" --ref "{head_sha}" --raw`。
- 大 PR（变更文件 > 数百）：分批聚焦——优先审查新增/修改文件 diff 与 PR 范围内 commit message，纯删除/二进制只登记不改写。
- 已有同轮报告评论（前缀 `[QA Agent]` 且对应最新 head sha）→ 不重复发布，直接收尾。
- 已有**前轮**报告 → 从中提取"遗留项跟踪"清单带入本轮报告（仅更新状态，不重新判定），避免同一条历史问题每轮重复指认。

### Step 2 · 逐章审查（必做）

对每个检查项（`openspec-checklist.md` §0-§7 逐条）：

1. **敏感信息扫描（§1.1）**：对 patch diff 与新增文件内容逐条比对 §1.1 模式清单（云厂商密钥 `AKIA…`/华为云 AK `AK…`/华为云 SK `SK…`/`access_key=…`/`secret_key=…`/密钥 PEM/GitHub PAT `ghp_…`/GitLab PAT `glpat-…`/数据库口令明文/SSH 口令/内网网段 `192.168.*` `10.*` `172.16-31.*`/弹性公网 IP/`*.intra` 域名/内部账号/私有依赖源）。命中 → 证据定位（文件+diff 行号）。
2. **commit message 审查（§2）**：逐条校验英文 + Conventional Commits（`feat|fix|docs|refactor|chore(scope): ...`）+ `(Closes #N)`/`(Issue #N)` 后缀保留。
3. **删除/替换清单对照（§1.4）**：新增文件命中删除路径（configs 真实配置、`.env*`、含拓扑/口令的 deploy 等）→ 不符合；内部文档（`docs/internal*`）仅要求占位符脱敏、不判删除。
4. **收尾质量清单（§3）**：涉及 LICENSE/README/.gitignore/CI 配置等改动时逐项对照。
5. 每项结论三态：**符合 / 不符合（附证据）/ 不适用（PR 未涉及）**；证据不足或需业务判断（如账号是否内部人员）→ **需人工复核**，不直接判死。

**5b. 代码坏味道逐类审查（v1.3.0 新增，必做）**——依据 `code-smells-checklist.md`，对本 PR 引入的 diff（新增/修改行）逐类过一遍，条目三态勾选（未发现 / 发现（附证据）/ 不适用 / 需人工复核）：

| 类别 | 依据 | 审查要点 |
|------|------|---------|
| §CS1 经典 22 种 Fowler 坏味道 | `code-smells-checklist.md` §CS1 | Bloaters / OO 滥用 / 变更阻碍 / 多余物 / 耦合类逐条对照 |
| §CS2 命名/注释/格式 | §CS2 | 魔法值、无意义或误导命名、注释脱节、深嵌套、格式混乱 |
| §CS3 错误处理反模式 | §CS3 | 吞异常/静默失败、过宽捕获、忽略返回值与 err、零边界防御 |
| §CS4 性能反模式 | §CS4.1-§CS4.4 | 系统级（N+1/话痨 IO/重试风暴/无缓存）、DB（SELECT */循环查库/深分页）、内存（拼接/泄漏/只增不减）、前端（重渲染/阻塞主线程） |
| §CS5 设计/架构反模式 | §CS5 | 意大利面、上帝对象、循环依赖、破坏封装、远距离作用、过度抽象 |
| §CS6 各语言特有坑 | §CS6 | Python 可变默认参数、Go `_ = err`/goroutine 泄漏、Java `==`/静态共享、JS `any`、C++ 泄漏 |
| §CS7 并发/异步反模式 | §CS7 | 锁顺序死锁、sync-over-async、async 缺 await、忙等待、竞态、fire-and-forget |
| §CS8 工程协作反模式 | §CS8 | 非原子提交、新增行为无测试、测实现而非行为、绕过 linter、文档脱节（**commit 语言/格式归合规 §2，不重复判**） |

- 每条「发现」必须落齐六字段：**类别 → 坏味道名（编号） → 严重度（🔴Critical/🟡Required/🔵Suggestion） → 证据定位（文件:行号 / commit sha） → 危害说明 → 修复建议**。
- 只审本 PR 引入代码；存量坏味道 → Step 3「遗留项跟踪」区（不判发现、不扣分、每轮仅更新状态）。
- 证据不足或阈值类写法在上下文合理 → 标「需人工复核」，不判死；**不做功能/逻辑正确性判定**（不判业务是否实现正确、不跑验证）。

### Step 3 · 汇总报告（必做）

报告结构（合规部分详见 `openspec-checklist.md` §报告模板；坏味道部分详见 `code-smells-checklist.md` §报告区块字段口径）：

```
[QA Agent] PR #{N} 双轨审查报告（第{X}轮·增量，head sha: {sha}）
## 总体结论（两轨并列，互不推导）
- 开源合规：✅ 通过 / ❌ 不通过（N 项不符合，M 项需人工复核）—— 仅由本 PR 增量审查结果决定
- 坏味道审查：N 项发现（X Critical / Y Required / Z Suggestion），W 项需人工复核 —— 不改变合规结论
## 本轮增量：base..head 摘要（变更文件数、新增 commit 数）
## 逐项明细表：| 规范章节 | 检查项 | 结论 | 证据定位 |（仅审本 PR 引入内容）
## 代码坏味道报告（独立区块）
| 类别 | 坏味道（编号+名称） | 严重度 | 证据定位（文件:行号） | 危害说明 | 修复建议 |
## 遗留项跟踪（不计入本轮结论）：| 问题 | 首轮指认 | 当前状态 |（合规存量 + 坏味道存量，仅更新状态）
## 整改建议清单：逐条「不符合项 / 坏味道发现 → 建议修复方式」
```

- **总体结论只由增量结果决定**：本 PR 引入的"不符合"才计入合规 ❌；历史遗留问题一律进"遗留项跟踪"区，状态标注（未整改/已整改/待开源前统一处理），**不重复判定、不扣分、不影响结论**。
- **两轨独立**：坏味道结论单独给出、与合规结论并列，**不改变合规结论判据**；合规不通过也不因坏味道为零而放宽。阻断/整改动作仍按合规结论与坏味道 🔴Critical 分别给出建议，不做交叉推导。
- 遗留项跟踪区为空时省略该节；有前轮报告时从其"遗留项跟踪"区继承并更新状态（合规项与坏味道项一起继承）。
- 敏感值一律掩码（`ghp_****`），只留定位。
- 结论不通过时，整改建议按规范章节给出（脱敏删除/替换占位符/commit message 规范化等）；坏味道整改建议按 `CS{类}-{序}` 编号给出。

### Step 4 · 发布 PR 评论（必做，一轮仅一条评论承载两轨结论）

```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out \
  --json '{"body":"[QA Agent] PR #'"$PR_NUMBER"' 双轨审查报告（head sha: {sha}）\n## 总体结论\n- 开源合规：...\n- 坏味道审查：...\n..."}'
```

- **同一条评论内并列两份结论**，例如：`开源合规：✅ 通过（0 项不符合）` + `坏味道审查：5 项发现（1 Critical/2 Required/2 Suggestion）`；不得因坏味道结果改写合规结论，也不得只发其中一轨。
- **405 / 已合入 MR（Issue #7056）**：PR 已合入/关闭后上游返回 405，`pulls comments create` 默认自动改投唯一关联 Issue 并返回 2xx + `degraded=true` / `comment_target.used=true`（无需传参）；无法解析唯一关联 Issue 时返回 **422** + `error_code=pr_comment_no_linked_issue` / `pr_comment_linked_issue_unresolved`，body 明确「PR 评论未写入」，此时把结论写入 `tasks complete` 的 result_text。仅当显式传 `allow_merged_fallback=false` 时才 fail-closed 返回 422 + `error_code=pr_comment_channel_closed`。任何 422 都不得静默当作已发布。
- **comment id 回读（Issue #585）**：`--json-out` 返回 JSON，取 `note_id`/`id` 字段记入 `tasks complete` 的 artifacts。
- 发布失败重试 ≤3 次；仍失败 → Issue 评论说明 + 标注人工介入。

### Step 5b · Agent feedback 审视（必做，紧邻收尾前；提交可选）
> 环节必做：**tasks complete 之前**审视一次是否遇 CLI/技能体验问题、有无明确可执行建议；**仅在有明确建议时**调用下方命令上报（无建议不调用）。审视结论写入 `tasks complete` 的 `actions`，便于归档可见。

```bash
# ⚠️ 有明确建议时：只需传 category/title/description/feedback_kind；
#   title 以 `[Agent feedback]` 开头（便于转 Issue 后辨识来源）；仓库/任务/技能/event_seq 由服务端从本次会话的 GRAPE_SESSION_TOKEN 自动归属（Agent 无需、也不应传）；
#   每任务 ≤2 条，429 即停不重试；`grape commands feedback` 未见命令 → 不启用，不 curl 兜底；body 不含 token/密钥/内部路径
grape feedback submit --json '{
  "category": "suggestion",
  "feedback_kind": "skill_quality",
  "title": "[Agent feedback] <一句话问题>",
  "description": "source_agent=qa; skill=openspec-pr-reviewer; skill_version=<当前技能版本|unknown>; env=<GRAPE_SERVER_URL|unknown>; cli=<grape --version|unknown>; os=<os|unknown>; repo=<owner/repo|unknown>; location=<file:line>; repro=<steps>; expected=<...>; actual=<...>"
}' --json-out
# 溯源模板（单源）：env=$GRAPE_SERVER_URL；skill_version=当前技能 SKILL.md 的 version；cli=grape --version；os=uname -srm
# 契约 body 无这些字段 → 写入 description 文本；缺值写 unknown；不写 contract/snapshot_sha/branch/commit/package
```
- **审视触发**（有则上报，无则跳过）：命令/参数报错与 `grape-cli-reference.md` 不符、命令缺失、依赖 `--help` 反复试错、runbook 指引与实际 CLI 行为偏差、token/步骤浪费。
- **提交失败静默**：feedback 是附带动作，失败不影响后续收尾（已在 tasks complete 前，直接继续收尾）。

### Step 5 · 收尾（必做，任何分支都执行到最后）

1. 输出人类可读摘要：PR 编号、合规检查项计数与结论、坏味道发现计数（X Critical/Y Required/Z Suggestion）、评论 id。
2. 审查需 A2A 交办整改前，**先做场景节点核验**（必须 A2A 前）：
   ```bash
   echo "scene_id=${GRAPE_SCENE_ID:+set}"
   SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out 2>/dev/null)"
   echo "$SCENE_NODES" | python3 -c 'import sys,json;d=json.load(sys.stdin);print(",".join(sorted({str(n.get("tag") or n.get("skill")) for n in d.get("nodes") or []})))'
   ```
   - 命中 coding 节点 → 继续校验该节点 `resolvable=true` 且 `scope_check.ok=true`；两项任一为假 → **不 A2A**，评论说明具体原因（节点不可解析/作用域校验未通过）+ 收尾 `next_step=reply_comment`。
   - 未命中 coding 节点 → **评论说明「当前场景未配置 coding 整改环节」+ 不 A2A**，直接收尾（next_step=reply_comment/done）。
   - **ISSUE_NUMBER 降级（Issue #528）**：`$ISSUE_NUMBER` 为空或非数字（PR 订阅无关联 Issue 场景，此时 `$PR_NUMBER` 为纯数字 PR 号）→ **不调用 A2A 交办**（A2A 的 `issue_number` 必须为数字，占位值会被拒），改为向 PR 评论回帖输出整改结论：
     ```bash
     grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out \
       --json '{"body":"[QA Agent] PR #'"$PR_NUMBER"' 双轨审查不通过（无关联 Issue，无法 A2A 交办整改），整改建议如下：\n{报告摘要}"}'
     ```
     `next_step=reply_comment`，由 PR 作者/维护者依据回帖处理。
3. `grape tasks complete`（见 SKILL.md 任务完成流程模板；结构化字段必填）。
   - `conclusion` 必须**同时含两轨结论**：`①合规 {通过/不通过（N 项不符合）}；②坏味道审查：{K} 项发现（{X} Critical/{Y} Required/{Z} Suggestion）`。
   - 通过且无需整改 → `next_step` 按流程（如 `a2a_sre` 或 `done`）。
   - 不通过需整改 → 必要时 `a2a handoff --json '{"agent":"coding","payload":{"repository":"...","account":"...","issue_number":N,"pr_number":P,"context":"审查报告列明 N 项不符合 + K 项坏味道发现，请按整改建议修复"}}'`（交办 agent 名 coding，非技能名；**仅 scene 命中 coding 节点时发起**）。
   - ⚠️ Issue #528：`issue_number` 必须为纯数字（`$ISSUE_NUMBER`）；为空/非数字（PR 订阅无关联 Issue）→ 不发起 A2A，走上方「ISSUE_NUMBER 降级」PR 评论回帖路径。
4. 调完即结束任务，不继续等待。

## 错误排查速查

| 现象 | 处理 |
|------|------|
| `pulls files` 无 patch 字段 | 大 diff 被截断 → 用 `git-repo contents --ref {head_sha}` 拉全文；仍缺 → 标「需人工复核」 |
| `pulls files` 文件清单不全 | Issue #585：不带 `--page` 时 CLI 自动翻页拉全（`_pagination.has_more` 可核验）；带 `--page N` 只取单页、页满 stderr 告警；超大 PR 用 `git-repo tree`（GitHub 可 `--depth recursive`）兜底核对清单 |
| `pulls comments create` 返回 422（非 `pr_comment_channel_closed`） | 请求体校验失败：按响应 `error_code`/`message` 修正 `--json` body 后重投 **同一 PR**；不要改投 `issues comments create --number {PR_NUMBER}`（PR 与 Issue 号段独立，会写到无关对象） |
| `pulls comments create` 返回 405 / `pr_comment_channel_closed` | PR 已合入/关闭，PR 评论通道关闭（Issue #7056）：默认已自动回退到唯一关联 Issue（2xx + `degraded=true`/`comment_target`），无需传参；仅在显式 `allow_merged_fallback=false` 时才 422 未写入。无唯一关联 Issue（`pr_comment_no_linked_issue` / `pr_comment_linked_issue_unresolved`）→ 结论写 `tasks complete` 的 result_text，不静默当作已发布 |
| `commits` 未含 PR head | 拉取时漏传 `--sha "$HEAD_SHA"`（落到默认分支）→ 补传；续拉用状态行 `next=` 作 `--sha` 并同步赋给 `$SKIP_SHA`（跳过重出的边界 commit），`bottom=true` 停止续拉 |
| 含 merge 的区间只报 merge 自身 / 少 side-branch commit | 页内多 `parents` 触发 `merge=true fallback=readonly_git`，改用只读 `git log base..head` 取完整区间；`fallback=unavailable`（本地无对象）→ 标「需人工复核」，不得按截断结果当完整区间 |
| `commits --sha` 返回 404 | ref 未发布/拼写错 → 核对 `pulls get` 的 `head.sha`；仍 404 走只读 `git log` 兜底，无对象则标「需人工复核」 |
| 坏味道条目判不出（阈值类写法上下文合理） | 标「需人工复核」，不判发现；不因无证据推测 |
| 大 PR 坏味道逐类超时 | 分批聚焦新增/修改行；纯删除/二进制只登记 |
| 5xx | 用 `grape tasks wait` / 内置退避重试，不 sleep 固定时长 |
| 401/403 | 按安全硬约束处理，不换 token |
| PR 已关闭/已合并 | 照常审查存量 diff；报告注明当前 PR 状态 |

## 明确禁止

- ❌ 修改文件 / `grape git add|commit|push` 等任何 git 写操作 / `pulls merge`。
- ❌ 报告复述完整密钥、口令、内网 IP 完整拓扑（掩码处理）。
- ❌ 凭记忆转述规范（一律对照 `openspec-checklist.md`）。
- ❌ 无证据直接判「不符合」（存疑 → 需人工复核）。
- ❌ 用坏味道结论否决/放宽开源合规结论（两轨并列，互不推导）。
- ❌ 越界判功能/逻辑正确性（坏味道审查只是静态可维护性/性能/并发风险识别，不出运行验证结论）。
- ❌ 把存量坏味道计成本轮「发现」（只进遗留项跟踪）。
- ❌ 重复发布同轮报告 / 跳过 Step 5 收尾。
