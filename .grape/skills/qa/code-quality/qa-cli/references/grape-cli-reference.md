# Grape CLI 参考（QA-CLI 版）

> 本技能**只使用 `grape` CLI**，统一使用系统注入的 **`$GRAPE_SESSION_TOKEN`**（任务级临时，随任务/会话失效）即可操作。
> 详细指南见 `grape-cli-guidance` 技能（命令分组 / token 作用域 / 错误排查 / 反模式），本文件是 QA 审查实际用到的命令与要点。
> 专题口径（复评取证 / issues 参数 / 能力边界 / 错误排查 / L0 锚点）见 `grape-cli-capability-boundary.md`。

## 核心原则（先读）

1. **命令是契约驱动的**：`grape <group> <verb> [--参数]` 由服务端 `/openapi.json`（或内置快照）动态生成。**不确定命令 → 先发现，别猜名字。**
2. **token 决定你能做什么**：`GRAPE_SESSION_TOKEN`（`tk_`）= 会话级，任务环境默认注入，覆盖本技能全部日常操作（workflows / Agent Context / git-repo）。账户/平台管理类（skills/auth/repos-managed…）对 `tk_` 返回 **403**，需 `GRAPE_API_TOKEN`（`grape_`）或 Web JWT——**本技能一般用不到**。
3. **读仓库用 `git-repo`，动工作流用 `tasks`/`a2a`，查 Issue/事件/上下文用 `issues`/`events`/`knowledge`。**
4. **结构化内容放评论，不硬改 Issue/PR 状态**：审查结论以 PR 评论 + 汇总评论落地；Issue 阶段/状态属 user 层，agent 不改。
5. **机器可读输出加 `--json-out`**；长 JSON 用 `--json @file.json`（不手拼内联）。

## 命令发现（拿不准命令名时必做）

```bash
grape --help                       # 全部命令 + 分类 + token 作用域提示（组级，毫秒级，可直接跑）
grape commands [pattern]           # 列出可调用命令；过滤：grape commands pulls
grape refresh                      # 重拉最新契约（或回退内置快照）

# ⚠️ 动词级 --help 慢（现场实测 2333ms 量级；慢 worker 会放大成「>120s 无输出」挂死）→ 一律包超时守卫
timeout 20 grape <group> --help        # 该组动词（含方法/body/Token scope/示例）
timeout 20 grape <group> <verb> --help # 完整：参数 + Body fields + Examples
```

> ⚠️ **命令名以契约为准，不要猜测**：不许 `grape commands | grep pulls`（用 `grape commands pulls`）；不许凭印象拼写，契约里不存在会报 `No such command`。
> ⚠️ **动词级 `--help` 探测必须带守卫**：`exit 124`（`timeout` 到期）或空输出 = **探测不可用**，**禁止原样重试**、禁止加大超时反复试；按下一节「--help 探测守卫与免阻塞降级链」降级取证。

## --help 探测守卫与免阻塞降级链

> 定位：**探测是可选的加速手段，不是必经路径**。契约快照 / `grape commands` / 本文样例能给出同一结论时，不要为一次 `--help` 把 worker 拖进阻塞。

### 判定表（守卫内探测结果怎么读）

| 探测结果 | 判定 | 唯一允许动作 |
|----------|------|--------------|
| `rc=0` 且输出含 `Options:` / `Body fields:` | **可用** | 按输出取值，证据源记 `--help` |
| `rc=124` | **不可用（超时）** | 立即降级；**禁止原样重试**、禁止加大 `timeout` 反复试 |
| `rc=0` 但空输出 / 无 `Options:` 段 | **不可用（空输出）** | 立即降级；不得把空输出读成「该命令没有参数」 |
| `rc≠0` 且 `No such command` / `No such option` | **命令或参数不存在** | 按提示改；改不动即降级到文档样例，不试错拼写 |

> `exit 124` 是 `timeout` 的到期码，**不是** CLI 的错误码：把它当「命令失败」重试，是本条最贵的坑（每次都吃满 20s，且结论依旧为空）。

### 三级降级链（前一级够用即停，全程零阻塞）

1. **① 仓库内契约快照（离线、零网络）**：`tools/contract/grape_cli_contract.json` 的 `commands["<组> <动词>"]` → `body_fields` / `options`。查必填 body 字段照抄：
   ```bash
   python3 - <<'PY'
   import json
   c = json.load(open("tools/contract/grape_cli_contract.json"))["commands"]
   k = "git-repo issues comments create"
   e = c.get(k, {})
   print(k, "| body:", e.get("body"),
         "| fields:", [(f["name"], "required" if f.get("required") else "optional") for f in e.get("body_fields", [])],
         "| opts:", sorted(o for o in e.get("options", {}) if o.startswith("--")))
   PY
   ```
   快照是**只读证据源**，版本可能差一档（本仓快照 `cli_version=grape 0.3.3`）：够判「body 是否必填、哪些字段必填、命令有没有 `--json`」即停；字段级细节要以 live 口径为准时再走 ②/③。
2. **② `grape commands <pattern>`（本机命令面，实测 375ms 量级）**：只回答**命令是否存在**，不列参数与 body；命中即证明命令名合法，参数/body 仍取 ① 或 ③。
3. **③ 文档已固化样例**：本文「常用命令」与「写端 body 契约（--json 四态）」的样例即最终兜底——**照抄样例发请求**，不要为了确认参数再探一次 `--help`。

### 耗时登记与复现命令（grape 0.3.4 现场实测）

| 探测 | 实测耗时 | 说明 |
|------|----------|------|
| 组级 `git-repo --help` | **274ms** | 毫秒级，可直接跑 |
| `commands <pattern>` | **375ms** | 降级链 ② 的证据源 |
| 动词级 `git-repo issues comments create --help` | **2333ms** | ≈8.5x 组级；慢 worker 放大为「>120s 无输出」 |

```bash
# 复现（同一 shell 连续取三次，单位 ms）
for c in "git-repo --help" "commands issues" "git-repo issues comments create --help"; do
  s=$(date +%s%N); timeout 20 grape $c >/dev/null 2>&1; rc=$?; e=$(date +%s%N)
  echo "$c -> $(( (e-s)/1000000 ))ms (rc=$rc)"
done
```

- **口径**：差值是**量级判据**（动词级秒级 vs 组级毫秒级），不是常量承诺；热契约缓存下绝对值明显变小（本机热态实测 306 / 147 / 309ms），但「动词级 > 组级」的次序与「慢 worker 可放大到分钟级」的风险不变。
- **写类命令探测一律守卫**：`comments create` / `comments update` / `pulls merge` / `a2a handoff` / `tasks complete` 的 `--help` 同样走服务端契约解析，慢且无输出时最易被误判成「命令不存在」→ Agent 转去猜 body → 猜错字段直接 `unknown request field(s)` / `HTTP 422`。**守卫只包 `--help` 探测，不包真实写请求**（写请求外加 `timeout` 可能在服务端已受理后中断本地会话，重新提交反而制造重复写）。

## 全局选项（根级，必须写在子命令之前）

> `--no-proxy` 为**根级全局选项**，位置固定在 `grape` 与子命令之间：`grape --no-proxy <子命令> ...`；写在子命令之后不会被识别/不生效。

- 语义：本次请求忽略环境中的 `*_proxy`（`http_proxy`/`https_proxy`/`all_proxy`）与 `NO_PROXY`，绕过代理直连。
- 触发场景：环境带上述代理变量时 grape 默认走代理，`issues detail`、`git-repo pulls get` 等请求可能 `request timeout (>30s)`；加 `--no-proxy` 后同命令 1-2s 返回。
- 自查方法（确认是否处于代理环境）：

```bash
env | grep -iE '^(http_proxy|https_proxy|all_proxy|no_proxy)=' || echo "无代理环境变量"
```

- 用法示例：

```bash
# 正确：根级选项写在子命令之前
grape --no-proxy git-repo pulls get --owner {owner} --repo {repo} --number {number} --json-out

# 错误：根级选项写在子命令之后，不生效
grape git-repo pulls get --no-proxy --owner {owner} --repo {repo} --number {number}
```

- 判读：加 `--no-proxy` 后同命令 1-2s 返回即代理故障，后续 grape 调用统一带根级 `--no-proxy`；仍超时才判定平台不可用/降级（见 `qa-troubleshooting.md` 错误排查速查）。

## 常用命令（QA 审查实际用到）

```bash
# 取 PR 详情（配置检查：title/body/head.sha/labels/assignee/user.login）
grape git-repo pulls get --owner {owner} --repo {repo} --number {number} --json-out

# CI 取证（commit check-runs）：⚠️ 子命令是 `checks list`（`pulls` 组下无 `checks`，写 `pulls checks` 报 No such command）
# 空壳判读：0.3.4 实测无 CI 观测时返回 {total_count:0, check_runs:[]}——不得当作「CI 通过」，
#   按 qa-runbook Step 4 三档降级到 ②/③；total_count>0 才记 evidence=checks:{n}
grape git-repo checks list --owner {owner} --repo {repo} --ref {sha} --json-out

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
#   grape git-repo issues comments create 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；
#   无关联 Issue → 结论写入 tasks complete result_text（见 qa-runbook Step 6 降级块）
grape git-repo pulls comments create --owner {owner} --repo {repo} --number {number} \
  --json '{"body":"[$AGENT_NAME] 审查报告 ..."}'

# 改写既有评论为「已修复」（契约已支持该命令，勿再假设不存在）
# 端点：PATCH /api/git-repo/{owner}/{repo}/pulls/{number}/comments/{comment_id}
#   --comment_id 用 create/list 返回的数字 note_id（hex id 兼容，服务端自动映射）；body 必填
#   body 先落文件，统一 --json @{file} 形式提交（长文本免转义；{body_file} 用 mktemp 生成的临时文件，
#   见 qa-runbook Step 1「update 样例」）
grape git-repo pulls comments update --owner {owner} --repo {repo} --number {number} \
  --comment_id {note_id} --json @{body_file} --json-out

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
#   ⚠️ 评论取窗能力边界（版本敏感，读前先 `timeout 20 ... comments list --help` 探测）：
#   0.3.3 及以下 / 契约 v2.3.0a1：只接受 --owner/--repo/--number/--json-out；**无分页**、无游标参数
#   （`--page` / `--per_page` / `--since` / `--comment_id` / `--before_id` 传入即 rc=2 `No such option`，样例里带上也照样失败）；
#   固定窗口（实测最近 20 条；上限由上游 provider 决定，不写死条数）、`created_at` 降序；出参是**对象信封** `{"comments":[…], …}`（元素键 id/body/user/target/created_at/updated_at），**非裸数组**，取值一律 `.comments`（勿按 `.[]`）；
#   0.3.3 及以下分页元数据（`total` / `page` / `per_page` / `has_more`）缺省会省略，但 `.comments` 恒为承载键；0.3.3 及以下无按 id 单条读取（0.3.4 起 `git-repo issues comments get --comment_id` 实测可用）——`git-repo issues comments` 实列 = create/delete/get/list/update，
#   `--comment_id` 用于 get 读取与 update/delete 改写/删除。
#   0.3.4 起实测已支持 `--page` / `--per_page`（`--per_page` 上限 100）：出参**仍是对象信封**，实测键集 = `comments` / `total` / `page` / `per_page` / `has_more` / `truncated`（**无 `_pagination`**，`_pagination` 只属 `pulls files`），取值一律 `.comments`；**支持时按页拉全至 `has_more=false`，不得把首屏当全量**。
#   窗口外 comment id 不得由缺失反推「未发布 / 不存在」，结论行标 `[degraded:comment-window]`、逐条回读记录行写 `unobserved: comment_id=…`（两层分写，不写同一行）；
#   截断判据（`git-repo issues get` 的 `.comments` 与 list 长度之差）、锚点回读三步与 `unobserved` 模板见 `qa-runbook.md`「评论取窗判据」。

# Issue 评论（body 以 [$AGENT_NAME] 开头，如 📌 关联 PR #{pr_number}）
grape git-repo issues comments create --owner {owner} --repo {repo} --number {n} \
  --json '{"body":"[$AGENT_NAME] 这是关联说明。"}'

# Issue 打标签（对应 Issue 是 bug 时 → ["bug","triaged"]；仅允许字段 labels/assignee/milestone_id/state）
# ⚠️ labels 必须传 JSON 数组；逗号字符串 `"bug,triaged"` 在 0.3.4 返回 HTTP 422（`'labels' must be an array of strings`）
grape git-repo issues update --owner {owner} --repo {repo} --number {n} \
  --json '{"labels":["bug","triaged"]}'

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
# ⚠️ commits 的 ref 过滤用 --sha {ref}；--ref 仅适用于 contents/tree，误用于 commits 会报 No such option '--ref'

# ✅ commits 出参为裸数组，元素顶层键 9 个（顶层无 message / date）：
#   sha / url / html_url / comments_url / commit / committer / author / parents / co_authors
# 提交说明 / 作者 / 时间都在嵌套层（GitCode v5 结构）：
#   commit.message / commit.author.email / commit.author.date / commit.committer.date
#   —— 顶层 author / committer 只是平台身份对象（email、type 必有，可能另含 id / login / name / object_id），不含时间
#   —— 顶层 committer.date 是平台记录时间（≠ commit.committer.date）；提交时间取 commit.committer.date
# ⚠️ 顶层无 message / date：.[].message、.[].date、.[].author.date 恒为 null —— 按顶层取是 qa 只能静态比对文件内容的根因
# ⚠️ commit.author 可能没有 name 键（xiaowu2119/hello-flask-2 实测仅 date / email）：作者用 email，或 (.name // .email) 兜底
# ✅ jq 取样（对实测仓取到非空提交说明 / 作者 / 时间）
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out \
  | jq -r '.[] | [.sha[0:8], (.commit.message|split("\n")[0]), (.commit.author.name // .commit.author.email), .commit.author.date] | @tsv'
# ✅ python3 取样（同上；本机无 jq 时用）
grape git-repo commits --owner {owner} --repo {repo} --per_page 20 --json-out | python3 -c 'import json,sys; [print(c["sha"][:8], c["commit"]["message"].splitlines()[0], c["commit"]["author"].get("name") or c["commit"]["author"]["email"], c["commit"]["author"]["date"], sep="\t") for c in json.load(sys.stdin)]'
# ⚠️ branches 是二层嵌套（比 commits 多一层 commit）：commit.commit.message / commit.commit.author.date
# ✅ branches 取样
grape git-repo branches --owner {owner} --repo {repo} --per_page 50 --json-out \
  | jq -r '.[] | [.name, (.commit.commit.message|split("\n")[0]), .commit.commit.author.date] | @tsv'
# ❌ branches 误用 commits 口径：.[].commit.message 取说明 → null；.[].author.date 同样为空（在 .commit.commit.author.date）
# branches 元素键：name / commit{commit{author,committer,message},sha,url} / default_branch / protected / description
# 合并审计另看 commits 的 parents[].sha（上游链）与 co_authors[]（合著者）
# 提交说明可能多行：取首行用 split("\n")[0]，全文直接取 .commit.message，勿在 shell 中拼接换行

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
grape issues events --owner {owner} --repo {repo} --number {n} --json-out   # 本域事件台账（seq 升序，返回 {events,segments,total}）
# 域口径：seq 归属不作为判据——只采信「本域当轮可读 + 返回 repo_key/issue_id 与目标一致」的 seq；
#   可读性随会话漂移，跨轮/跨会话不互证；404 只表示「不在本后端台账」，不得推断「不属于本域/对方读数错误」（见 qa-runbook-analysis.md Step A4）

# 审核点（pending_review）：审查通过需合入确认/用户拍板时；session_only；--issue_id=需求卡片内部 id（优先 $GRAPE_ISSUE_ID，未注入降级 issues detail 的 id）；changed:true=成功
# 决策归当前待审核节点 owner；非 owner 调用返回 403 detail{error_code:"review_owner_mismatch",owner,suggested_actions}
grape issues pending-review --issue_id ${GRAPE_ISSUE_ID:-{id}} \
  --json '{"review_points":"PR #N 审查通过，请确认是否合入","references":"PR #N"}'
# 审查不通过分支只登记质疑（不决策、不改 stage/state/owner）：qa/sre/issue/coding 均可调用
grape issues review-points --issue_id ${GRAPE_ISSUE_ID:-{id}} \
  --json '{"review_points":"PR #N Critical(src/a.py:42)：...","references":"PR #N"}'
# 审核通过（用户确认后）：target=done（最终合入）/ processing（继续）
grape issues review-pass --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"target":"done","evidence":"用户确认合入（评论 id）"}'
# 审核打回（用户要求修改）：target=processing / awaiting_input
grape issues review-reject --issue_id ${GRAPE_ISSUE_ID:-{id}} --json '{"target":"processing","reason":"用户要求修改：{要点}"}'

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

- 所有命令支持 `--json-out`（机器可读单行 JSON）；出参结构 = GitCode 平台实际结构。**分页能力按命令实列而异（不是全局断言）**，以守卫内探测 `timeout 20 grape git-repo <verb> --help` 为准（`exit 124` / 空输出 = 探测不可用 → 按「--help 探测守卫与免阻塞降级链」降级，禁止原样重试；实测 grape 0.3.4 / 契约 v2.3.0a1）：
  - `git-repo issues list` / `git-repo pulls list` / `git-repo milestones`：`--page` + `--per_page`（真分页；`--page` 自 1 递增，本页条数 < `--per_page` 即末页）。
  - `git-repo branches` / `git-repo commits`：仅 `--per_page`（**无 `--page`**，单页内取）。
  - `git-repo issues comments list` / `git-repo pulls comments list`：**0.3.3 及以下无任何分页 / 游标入参**（固定窗口，实测最近 20 条；上限由上游 provider 决定，不写死条数）；**0.3.4 起实测支持 `--page` + `--per_page`（`--per_page` 上限 100）**，先 `--help` 探测，支持则分页拉全。能力边界见上方 comments list 注记；参数不存在时报 rc=2，不要靠试错确认。
- 契约不可达时 CLI 自动回退**内置契约快照**（`grape refresh` 显示来源）。
- **请求体必填类端点**（`tasks complete` / `feedback submit` / `a2a handoff` / `issues pending-review` 等）：不带 `--json` 时 CLI 只发空 body（`--dry-run` 可见 `body: (none)`），平台返回 **HTTP 422 `body Field required`**。即「`grape <cmd>` 裸命令」不可执行，必须按契约快照 `tools/contract/grape_cli_contract.json` 的 `body_fields` 补 `--json`（样例：`qa-runbook.md` Step 6c / Step 7）；确需 live 字段细节才 `timeout 20 grape <group> <verb> --help`，`rc=124` 或空输出立即降级、不重试（见「--help 探测守卫与免阻塞降级链」）。此类 422 不是 token/权限问题，勿换凭据重试。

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

## 写端 body 契约（--json 四态）

> 口径来源 = `git-repo issues comments create` 的 **0.3.4 live `--help`** 实列（逐字）：
> `Body fields: allow_cross_issue (boolean), allow_platform_fallback (boolean), body* (required string)`；
> `Long JSON body hint: use --json-file <path> (recommended), --json @file.json, or --json - for stdin (multi-line, no escaping)`；
> `Options: --owner / --repo / --number / --json / --json-file / --json-out / --dry-run`。
> 即 body 面三个字段：**`body`（required string）**、**`allow_cross_issue`（boolean，可选）**、**`allow_platform_fallback`（boolean，可选）**；`pulls comments create` 同样接受这三个字段（0.3.4 live `--help` 实列同为 `allow_cross_issue (boolean), allow_platform_fallback (boolean), body* (required string)`），两命令 body 面同构。
> 请求体必填 ≠ 命令行必填：这两个端点的 `--json` 系列是**投递方式**，`body` 是**请求体字段**——丢了 `body` 得 `HTTP 422 body Field required`，字段名写错得 `unknown request field(s)`。

### 四态（同一份 body 的四种投递方式，取舍见下表）

| 态 | 写法 | 适用 | 备注 |
|----|------|------|------|
| ① 内联 | `--json '{"body":"…"}'` | 短 body、单行 | 引号/换行要转义，长文本最易出错 |
| ② `@file.json` | `--json @path.json` | 长 body | 先落文件（完整 JSON 对象），免转义 |
| ③ `-`（stdin） | `--json -` | 管道 / here-doc 生成 | 不落盘，适合已在流里的 body |
| ④ `--json-file` | `--json-file path.json`（`-` 亦读 stdin） | 长 body | live 标注为推荐写法，语义比 `@` 更明确 |

```bash
# ① 内联：短 body 单行
grape git-repo issues comments create --owner {owner} --repo {repo} --number {number} \
  --json '{"body":"[$AGENT_NAME] 📌 关联 PR #12"}' --json-out

# ② @file.json：长 body 首选——先落文件（文件内容是完整 JSON 对象），免转义
printf '{"body":"[$AGENT_NAME] 🌱 审查报告…（可含换行）"}\n' > "$RUN/body.json"
grape git-repo issues comments create --owner {owner} --repo {repo} --number {number} \
  --json @"$RUN/body.json" --json-out

# ③ -（stdin）：body 由管道生成，不落盘
printf '{"body":"[$AGENT_NAME] 📌 关联 PR #12"}\n' \
  | grape git-repo issues comments create --owner {owner} --repo {repo} --number {number} \
      --json - --json-out

# ④ --json-file "$RUN/body.json"（0.3.4 live 推荐写法，等价 ②；`--json-file -` 亦读 stdin）：grape git-repo issues comments create --owner {owner} --repo {repo} --number {number} --json-file "$RUN/body.json" --json-out
```

- **④ 为什么写成注释行**：本仓契约快照为 `cli_version=grape 0.3.3`（生成于 2026-11-17），`--json-file` 尚未收录；写成可执行行会被 drift 门判 `unknown option`。照抄时去掉行首 `# ` 即可；快照追上 0.3.4 后本行转为普通样例（与「探测守卫与免阻塞降级链」① 的版本差同源）。
- **发前自检（零副作用）**：把样例末尾的 `--json-out` 换成 `--dry-run --json-out`，回显 `dry_run:true` 且 `body` 与预期一致才真发。四态已实测（`rc=0`，body 均被正确解析）；`allow_cross_issue` 亦经 `--dry-run` 实测被原样收下，属可选字段，不传即默认行为。
- **`unexpected positional argument` / `No such option '--json-file'`**：先确认 CLI 版本（`grape --version`）；0.3.3 及以下只有 ①②③，④ 不可用即按 ② 投递，不换写法硬试。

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


## 复评取证 / issues 参数 / 能力边界 / 错误排查

> 以下专题已下沉到 `grape-cli-capability-boundary.md`，需要时按主题查阅：复评增量取证命令口径、`issues` 子命令参数口径（三套）、评论读取与事件窗口目标契约、能力边界与绕行、错误排查、L0 锚点新鲜度判定。

## 退出码

`0` 成功 · `1` 通用/配置错误（缺 token/网络/超时） · `2` 用法错误 ·
`>=400` HTTP 状态透传（如 `401`） · `130` Ctrl+C。

## 反模式（禁止）

- ❌ 凭印象/经验拼命令名或 `--参数` —— 先走降级链 ① 契约快照 / `grape commands <pattern>`；`--help` 只在 `timeout 20` 守卫内用，`exit 124` 或空输出即降级，不得原样重试。
- ❌ `grape commands | grep ...` —— 用 `grape commands <pattern>`。
- ❌ `grape api ...` —— 该命令**已移除**（曾是逃生舱），一律走契约命令。
- ❌ 大 JSON 手拼内联 —— 用 `--json @file.json`。
- ❌ 用 `tk_` 会话 token 打账户/平台管理接口（会 403）—— 需要时切换 `grape_`/JWT。
- ❌ 用 `cat`/`ls`/`grep` 直接翻 workspace / Grape 系统文件采集证据 —— 一律走 `grape git-repo`（仅 `session_history.json` 例外可读）。
- ❌ 中间步骤单独发评论 —— 所有评论统一在最后合并发送。
- ❌ 靠首屏读回 `comments list` 判定评论发布成败 —— 发布成功判据 = `comments create --json-out` 返回的**非空 `id`**；0.3.3 及以下 `git-repo issues comments list` / `git-repo pulls comments list` 无 `--page`/`--per_page`（仅 `--owner`/`--repo`/`--number`/`--json-out`，默认第 1 页约 20 条、出参无 `_pagination`），评论数超一页必然读不回新评论（不是发布失败）；0.3.4 起支持 `--page`/`--per_page`，先 `--help` 探测、支持则按页读回，参数不存在时不要靠试错重试（复核序列见 `qa-runbook.md` Step 6）。

## 安全与边界（必须遵守）

1. **凭据只用 grape CLI 三通道（`GRAPE_AUTH_READY` / `$GRAPE_SESSION_TOKEN` / `$GRAPE_AUTH_FILE`，token 为空≠未认证）**：不得从数据库、配置文件、日志、历史、环境变量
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
