# QA-CLI 命令发现降级与错误排查速查

> 本文件承载 **命令发现降级**、**错误排查速查（含 429 归因报文与读抖动重试口径）**、**明确禁止**与**版本记录**；分析阶段见 `qa-runbook-analysis.md`，执行阶段见 `qa-runbook.md`。
>
> **版本来源（version_source）**：以 `$GRAPE_WORK_BRANCH` 为开发基线；注入副本若与本基线不一致，以基线为准重读（`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "skills/qa/code-quality/qa-cli/references/qa-troubleshooting.md" --ref "$GRAPE_WORK_BRANCH" --json-out`）。

## CI 取证三档降级（对照 `qa-runbook.md` Step 4）

> 前档有结论即停；每档结论必须带证据来源（observed/unobserved），不得静默跳过。

```bash
# CI 状态取证（三档降级：前档有结论即停；每档结论必须带证据来源，不得静默跳过）
HEAD_SHA="$(grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out | jq -r '.head.sha // empty')"
CI_EVIDENCE=""; [ -z "$HEAD_SHA" ] && CI_EVIDENCE="unobserved(reason=empty)"
# ① checks 查询（优先）：GET /commits/{ref}/check-runs；total_count>0 → checks:{n} 命中即停
#    total_count=0（0.3.4 空壳 {total_count:0,check_runs:[]}）→ ②
if [ -n "$HEAD_SHA" ]; then
  CI_N="$(grape git-repo checks list --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$HEAD_SHA" --json-out 2>/dev/null | jq -r '.total_count // 0' 2>/dev/null || echo 0)"
  [ "${CI_N:-0}" -gt 0 ] && CI_EVIDENCE="checks:${CI_N}"
fi
# ② 仅当 CI_EVIDENCE 为空才走（档①已命中不执行）：工作流定义
if [ -z "$CI_EVIDENCE" ] && [ -n "$HEAD_SHA" ]; then
  WORKFLOW_JSON="$(grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$HEAD_SHA" --path .github/workflows --json-out 2>/dev/null || true)"
  # 隐藏目录 contents 易 404：先 tree --depth single 证明 .github/.gitcode 存在，再逐层 contents -path {dir} 取清单、逐文件 --raw
  [ -z "$WORKFLOW_JSON" ] && WORKFLOW_JSON="$(grape git-repo tree --owner "$REPO_OWNER" --repo "$REPO_NAME" --ref "$HEAD_SHA" --depth single --json-out 2>/dev/null || true)"
  [ -n "$WORKFLOW_JSON" ] && CI_EVIDENCE="workflow-file" || CI_EVIDENCE="unobserved(reason=workflow-unreadable)"
fi
# ③ 仅当 CI_EVIDENCE 为空或 unobserved 才走：本工位物化 PR head 后按仓门禁入口执行（顺序见 references/worktree-absent-fallback.md §2.1）
#    ① scripts/run-checks.sh ② scripts/check-all.sh ③ 组成门禁 → CI_EVIDENCE=local-recompute({cmd},rc={n})
```

- 证据标注与三档判据（含原因码闭集 `empty`/`404`/`403`/`checks-empty`/`checks-unreadable`/`workflow-unreadable`/`materialize-failed`、红线）见 `qa-runbook.md` Step 4「CI 取证硬口径 / 结论必须带证据来源」两节。

## 命令发现降级（`--help` 探测须守卫）

> 本 runbook 各步命令都是**已固化样例**，照抄即可、**不需要**探测。只有本文未覆盖的新命令/新参数（或既有命令报 `No such option`）才走本节；走本节时按序降级，**不得**无守卫直接探 `--help`。

| 探测结果 | 判定 | 动作 |
|----------|------|------|
| `rc=0` 且输出含 `Options:` / `Body fields:` | 可用 | 按输出取值 |
| `rc=124` / `rc=0` 但空输出 | 不可用 | 立即降级；**禁止原样重试**、不加大超时反复试 |
| `No such command` / `No such option` | 命令/参数不存在 | 按提示改；改不动即降级到样例 |

```bash
# 守卫内探测（动词级 --help 现场实测 2333ms 量级，慢 worker 可长时间无输出）
timeout 20 grape <group> <verb> --help; echo "rc=$?"   # rc=124 或空输出 = 探测不可用 → 立即降级
```

1. ① `tools/contract/grape_cli_contract.json` 的 `commands["<组> <动词>"]` → `body_fields` / `options`（离线、零网络；本仓快照 0.3.4，字段级细节可能与 live 差一档）
2. ② `grape commands <pattern>`（实测 375ms 量级）——只回答命令是否存在，不列参数
3. ③ 本 runbook / `references/grape-cli-reference.md` 的固化样例——照抄发请求

- 写类命令（`comments create` / `comments update` / `pulls merge` / `a2a handoff` / `tasks complete`）的 `--help` 同受此约束：探测卡住时最容易被误判成「命令不存在」→ 转去猜 body → `unknown request field(s)` / `HTTP 422 body Field required`。**守卫只包探测，不包真实写请求**（写请求加超时可能在服务端已受理后中断本地会话，重提反而制造重复写）。
- 耗时差值是**量级判据**（组级 274ms / `commands` 375ms / 动词级 2333ms），不是常量；复现命令与判定表全表见 `references/grape-cli-reference.md`「--help 探测守卫与免阻塞降级链」。

## 错误排查速查

| 现象 | 处理 |
|------|------|
| `No such option '--path'. Did you mean '--depth'?` / `No such command 'search'` / `HTTP 400: 该平台（gitcode）暂不支持递归树` | 无递归树与全仓检索：`git-repo tree` 仅 `--depth single`，逐层 `contents --path {dir} --ref {sha}` 列举，落点用 `--ref {sha}` 锚定，本地已物化仓可 grep；tree/contents 细则只加指针见 #12386 |
| `No such command 'diff'` / `No such command 'compare'` | `pulls` 无 diff/compare：用 `grape git-repo commits --sha {head}` 与 `--sha {base}` 两列表做集合差，再 `grape git-repo pulls files --number {pr}` 取变更文件集；祖先关系不可机械判定时标 `unobserved(no-compare)` |
| `No such option '--timeout'` | `--timeout` 仅根级：改 `grape --timeout {N} <子命令> ...`；长 body 用 `--json-file {path}`（缺文件报 `cannot read --json file '...'`），不用子命令位 `--timeout` |
| 裸调用组命令（如 `grape git-repo pulls`）rc=2 且输出 `Usage:` 文本 | 必须显式到动词（`grape git-repo pulls list`）；禁止裸调用重定向落盘当 JSON；`--json-out` 解析用 `json.loads(..., strict=False)` 兜底裸控制字符（#9310） |
| `No such command 'tags'` / `No such command 'releases'. Did you mean: milestones?` / `No such command 'credentials'` | 无 tags/releases/credentials：发布状态读 `CHANGES.md` + 包内 `__version__`，里程碑用 `grape git-repo milestones`，凭据按 401 / `grape tasks current` 判定 |
| `HTTP 422 ... 'labels' must be an array of strings` | `labels` 必须传 JSON 数组（`["a","b"]`），逗号字符串被拒；先 `git-repo issues get` 回填 body 防覆盖 |
| `timeout` 到期 `rc=124` / 探测空输出 | `--help` 探测不可用（动词级慢）→ **立即降级、不重试**，见「命令发现降级（`--help` 探测须守卫）」 |
| `No such option '--event_id'` | `events detail` 仅接受 `--seq`（台账主键）：参数名写错≠事件不存在，改用 `--seq` |
| `events detail --seq` 404 / `issues events` 403 | seq 不在本后端台账 / 跨仓权限边界：用 `issues events` 取本域 seq 复核，**不得**判「不属于本域 / 对方读数错误」（见 `qa-runbook-analysis.md` Step A4） |
| `No such option '--category'` / `'--title'` / `'--description'` | `feedback` 的 `submit` 子命令无独立字段旗标（category/title/description 是 **Body fields**，三者必填）→ 改用 `--json`（或 `--json-file`）请求体，把字段放入 body（见 Step 6c） |
| `No such command 'X'` | 命令名错，核对 runbook / reference；仍不确定才 `grape commands <关键词>` |
| `unknown request field(s): ...` | `--json` 字段不在允许集：先按契约快照 `tools/contract/grape_cli_contract.json` 的 `body_fields` 删多余字段；确需 live 字段细节才 `timeout 20 grape <group> <verb> --help`（`rc=124` / 空输出立即降级、不重试） |
| `HTTP 422 ... body Field required` | 请求体必填端点未带 `--json`（`tasks complete` / `feedback` 的 `submit` / `a2a handoff` / `issues pending-review`）→ 补 `--json` 请求体（Step 6c / Step 7 样例）；不是 token 问题 |
| 401 凭据失效 | 说明"凭据已失效"，不换 token |
| 403 账户/平台类 | 说明需 `grape_`/JWT，本技能一般不涉及 |
| `contents` 路径不存在 / 无基线 | 用 `tree --depth single` / `contents --path ""` 定位 |
| `git -C <WS> rev-parse` 报 `fatal: not a git repository` / 输出非 `true` | 工作区无目标仓库 worktree（仅注入目录）→ 按 `references/worktree-absent-fallback.md` 路径 A 物化 PR head（`refs/merge-requests/N/head`，失败直取 `head.sha`）后复跑门禁；物化失败转路径 B 静态取证并标 `unobserved(环境不满足: materialize-failed)`，不判通过、不跳过 |
| `pulls merge` 成功 | **必须跟随 A2A 交办 sre agent**（`a2a handoff agent=sre`），否则 SRE Agent 收不到后续部署/发布任务 |
| `pulls merge` 失败（409 冲突） | 评论说明不可合入原因，不强行合并；**不 A2A sre** |
| 评论 `create` 返回 409（发布前一致性断言） | **未写入**：先按响应 `detail` 区分成因——目标单≠任务单→同 payload 加 `"allow_cross_issue":true` 重发 **≤1 次**；`idempotency_in_flight`→换新幂等键；仍 409 → 结论完整落 `tasks complete` 并按 `grape git-repo issues comments create` 降级，**不丢结论、不盲目重试**。排障方向是 `--number` 目标单是否误指他单（≠会话任务单），**不是**「疑似暂存文件被其他会话覆写」 |
| `pulls comments create` 405 | **GitCode v5 API 端点方法级拒绝（open/merged PR 均可触发，非 PR 状态问题）** → 降级 `grape git-repo issues comments create` 发关联 Issue 评论（body 注明 PR 编号 + 降级原因）；无关联 Issue → 结论写入 tasks complete result_text（见 Step 6 降级块） |
| `grape git-repo pulls checks` 报 `No such command` | `pulls` 组无 `checks` 子命令（0.3.4 实测）；commit check-runs 查询用 `grape git-repo checks list --owner … --repo … --ref {sha} --json-out`（空壳 `{total_count:0,check_runs:[]}` → 按 Step 4 三档进入 ②/③），不重复试错 |
| `request timeout (>30s)` / `base_url unreachable`（含/不含代理） | ① 环境含 `*_proxy`/`NO_PROXY`：先根级 `--no-proxy` 重试一次（根级选项须在子命令之前），同命令 1-2s 返回即代理故障，后续统一带 `--no-proxy`；② 仍超时或无代理：按 `references/env-and-params.md`「服务端基址可达性」用**同域** per-domain 基址（issues 类 `$GRAPE_ISSUE_BASE_URL` / git-repo 类 `$GRAPE_VCS_BASE_URL` / A2A 类 `$GRAPE_A2A_BASE_URL`）作根级 `--base-url` 一次性覆盖重试一次；不硬编码、不盲传 `--base-url "$GRAPE_SERVER_URL"`、不反复换地址试错；`$GRAPE_BASE_URL` 公共网关对 `tk_` 返回 401/403 时直接跳过（凭据域不符） |
| `HTTP 429` / 读抖动（含 404↔200） | F1：**归因**：报错体含 `Threshold: 1W times per user per hour`（含 `unregisteredUser` 变体）即判 GitCode 上游配额限流，**不是** 401（凭据失效）/403（权限不足）/404（对象不存在）；先判命令幂等：**只读**可同值重试（退避 `1s→2s→4s`、最多 3 次、`Retry-After` 优先）；404↔200 抖动以**结果指纹比对**确认稳定，3 次未稳定标 `unobserved(404↔200-jitter)`；**写命令禁止盲重试**，先只读回读确认是否落地再补发。F2：**影响面**：`git-repo` 读（`pulls get`/`pulls files`/`contents`/`commits`）与写（`comments create`/`issues update`）受影响；`issues`/`skills` 原生端点（`grape issues detail`、`grape skills list`）不受影响、可继续取证；详见下节「429 / 读抖动重试口径」 |

## 429 / 读抖动重试口径

> HTTP 429 = 平台限流/读抖动，**不是**身份或参数错误。先判命令是否幂等，再决定重试；写命令以「读回判定」替代盲重试。

### 可重试 vs 不可重试

| 类别 | 命令（示例） | 处置 |
|------|--------------|------|
| 幂等只读（可同值重试） | `pulls get\|files`、`pulls comments list`、`issues get`、`git-repo issues comments list`、`commits`、`branches`、`contents`、`tree`、`events list\|detail` | 同值重试（参数不改），退避 `1s → 2s → 4s` 带随机抖动，最多 3 次；有 `Retry-After` 按其值等待；3 次仍 429 → 标 `[degraded:rate-limit]`，在结论/`result_text` 注明未取得读数，不判「无数据」 |
| 非幂等写（禁止盲重试） | `comments create\|update\|delete`、`pulls merge`、`a2a handoff`、`tasks complete`、`issues pending-review\|review-pass\|review-reject`、`feedback` 的 `submit`、`issues update` | **不重试**。429/超时后先只读回读（如 `comments list` / `issues get` / PR `state`）确认是否已落地；未落地才按原值补发一次，已落地只记账不重复写 |

### 404↔200 读抖动

- **现象**：同一只读请求偶发 404、重试又 200——不是对象不存在，是跨副本/缓存一致性抖动（原 #4580）。
- **口径**：按幂等只读**同值重试**（不改参数），退避同上；每次对 `--json-out` 出参做**结果指纹比对**（关键字段串联哈希，如 `state|head.sha|total_count`），指纹一致且非 404 才取证完成。
- **放弃判据**：3 次退避后仍 404↔200 未稳定 → 记 `unobserved(404↔200-jitter)`（`[degraded:404-200-jitter]`），**不判「对象不存在」、不判发布失败**；写命令不适用（仍走读回判定）。

### 降频与写法

1. **同值重试只改变等待时间，不改变参数**：不得借重试换 `--per_page` / `--owner` / `--number` 等去规避限流；确认参数本身正确再退避。
2. **减少调用频次**：评论/文件清单先取一次并在本轮内复用结果，不在循环里反复拉取；分页优先 `--per_page 100` 一次拉全，避免逐条探测。
3. **禁止并发打满**：批量读按串行或并发上限 4 执行；出现 429 立即降到串行并放大退避。
4. **区分状态码**：`401` = 凭据失效（换 token 无意义），`403` = 无权限（需管理员/维护者），`404` = 对象不存在/不可见，均**不按 429 重试**。
5. **记录口径**：重试次数与最终结果写入 `tasks complete` 的 `actions` / `result_text`（如 `retry=429 attempts=3 degraded=rate-limit`），不把 429 写成发布失败或「无评论」。
6. **A2A 失败态不得记「跳过」**：`a2a handoff` 非 2xx / 超时 / 出参无 `handoff_result:"ok"` 且无平台事件 `seq` 留痕 → 一律记 **失败** 并附实际重试次数（如 `a2a handoff failed retry=2`）：报告「节点执行表」该节点状态写「失败」+ `retry={n}`，`actions` 同口径记录；**不得**记「跳过」、不得降级成「未执行」，也不得据此宣称已交棒。

## 明确禁止

- ❌ 改写 Issue 正文/原始需求描述——审查或整改结论**一律走评论**；确需变更需求只在评论中提出建议，由人工决定（B5）。
- ❌ 用 `cat`/`ls`/`grep` 翻 workspace / Grape 系统文件采集证据（仅 `session_history.json` 例外可 read；**探针例外**：无 worktree 判定门只允许 `git -C … rev-parse`（`--is-inside-work-tree` / `--show-toplevel`）与 `test -d`，见 `references/worktree-absent-fallback.md`）。
- ❌ 中间步骤单独发评论——所有评论统一最后发送。
- ❌ 评论作者为 Agent 且正文无人工指令时重走审查链（重发审查报告 / 重复置 `pending_review` / 发起 A2A）；此类轮次仅允许 Step 6b 短路段：只读核对 + 至多一条 `[qa-awaiting-human]` 幂等提示。
- ❌ 直接合并 PR / 修改 PR 代码 / 删除 PR。
- ❌ **`pulls merge` 成功后不 A2A 通知 sre**（`git-repo pulls merge` 完成后必须 `a2a handoff agent=sre`，否则 SRE 收不到后续部署/发布任务）。
- ❌ 不因"等待"跳过 Step 7（tasks complete）。

## 版本记录

- 2.4.6（2026-12-25）：`qa_verdict_inconclusive` 门禁前置条件与 `tasks complete` 轻量交棒路径（`verdict=fail` / `next_hop=coding`）细化下沉至 `qa-verdict-handoff.md`（Issue #14015）；按 PR head 复跑仓库自带测试下沉至 `qa-pr-head-repro.md`（Issue #13796）；429 行就地补上游配额归因报文与影响面边界（Issue #13802）；`qa-runbook.md` 压缩回 474 行并回退基线豁免上限。
- 2.4.5（2026-12-13）：前置凭据门禁改三态（Issue #6562）——原门禁只认 `$GRAPE_SESSION_TOKEN`，而 dsh / aishell 系引擎 spawn 子进程时按 `/KEY|PASSWORD|SECRET|TOKEN/i` 清洗 env，凭据只以 0600 文件（`GRAPE_AUTH_FILE`）到达任务，导致任务在「前置检查」中止；现判据为 `GRAPE_AUTH_READY=1` / 非空 `GRAPE_SESSION_TOKEN` / 可读且非空 `GRAPE_AUTH_FILE` 任一成立，`scripts/post_pr_report.sh` 同口径（不再单认 env token）；门禁守卫脚本改语义锚点，不再绑旧文案。
- 2.4.4（2026-12-10）：`issue_comment` 触发轮回执通道固定（Issue #13453）——Step A0 判据 A 审查报告主通道固定为触发 Issue 评论（`grape git-repo issues comments create`，body 标注所审 PR 编号并引用触发评论），PR 行内评论降为旁路；Step 6 新增该触发轮发布模板与「`create --json-out` 返回非空 `id`」成功判据，405/不可写时反向降级发 PR 行内；Step 7 记回执落点；消除「`issue_comment` 入口分派」悬空引用并就地补判据 A/B。
- 2.4.3（2026-12-10）：服务端基址可达性（Issue #13435）——Prerequisites 新增第 8 项探测门（`timeout 12 grape --timeout 8 tasks current --json-out`），`references/env-and-params.md` 新增 `GRAPE_BASE_URL`/`GRAPE_ISSUE_BASE_URL`/`GRAPE_VCS_BASE_URL`/`GRAPE_A2A_BASE_URL`/`GRAPE_BASE_URL_SOURCES` 语义与「服务端基址可达性」段（同域 per-domain 基址作根级 `--base-url` 一次性覆盖重试一次、不盲传 `--base-url "$GRAPE_SERVER_URL"`、不硬编码、不落盘、不反复换地址）；本文件「错误排查速查」超时行扩为「代理 → 同域基址」两级回退，并明确 `GRAPE_BASE_URL` 公共网关对 `tk_` 返 401/403 时跳过（凭据域不符）。
- 2.4.2（2026-12-10）：流程判据与标记文件收敛（Issue #13365）——复核标记降级为可选缓存，主判据改为报告 `review_head_sha` 对比 `pulls get` 的 `head.sha`；PR 场景改为读 PR 评论线程（与发布同通道），写入失败记 `marker=unwritable` 且禁止静默退化为全量首审；报告主判据取「最近一条」报告（按 `created_at` 择新，不依赖 `pulls comments list` 默认 desc 顺序）；纯 PR 事件（`ISSUE_NUMBER` 为空）跳过 Issue 回退通道，不把「号为空」判成 `report=unreadable`；Step A2 三分支收束为单一脚本出口 `review_decision=first|recheck|unchanged`，报告与标记同权参与等值判定；只读重试退避对齐全仓 `1s→2s→4s`；报告模板本体补六态节点执行表（自检与模板同源）；A2A 非 2xx/超时记「失败」+ `retry={n}`，不记「跳过」；Step 7 回读拆为 complete 后任务态与 PR 合并态两段（merged / open-待拍板），不一致才记 unobserved；409 断言固定正文首句主语并禁按频次判定。
- 2.4.1（2026-12-09）：规范门整改（Issue #13422）——按 K3 主题拆分：`qa-runbook.md` 收敛为 Step 1–7，新增 `qa-runbook-analysis.md`（A0–A3）与本文件（命令发现降级/错误速查/明确禁止/版本记录）；`grape-cli-reference.md` 下沉能力边界、issues 参数、复评取证、L0 锚点到 `grape-cli-capability-boundary.md`；错误速查新增「429 / 读抖动重试口径」（只读同值重试 `1s→2s→4s`、写命令禁止盲重试；含技能读端点 404↔200 抖动——同值重试 + 结果指纹比对、3 次未稳定标 `unobserved(404↔200-jitter)`），Step 6 同步读命令 429 与 404↔200 同值重试口径；补 B5「结论一律走评论、不得改写 Issue 正文/原始描述」；清理 `<空>`/`<原因>` 尖括号占位符。同期 Step 4 CI 取证改为**三档降级**（`checks list --ref` → 空则 `contents --ref`/`tree` 取工作流定义（隐藏目录 404 走 tree 证明存在）→ 本工位按仓门禁复算），结论行强制带证据来源（observed/unobserved + 证据/原因码）；新增 Step 5b「评审 revise 归因与落点回写」（问题→文件:行→回写位置，仓库避坑区幂等回写/复审回填）；Step 6 补同状态回执止链判据（同一来件 comment id 只回一条；串预算 receipts≤2、terminus≤1，并入唯一折叠出口行）；修正 `pulls checks` 误写为 `checks list --ref`（Issue #13416）；另承接 #13347：Step 6 评论回复补「发布前一致性断言」5 条口径（判定维度=`--number` 目标单≠会话任务单，非正文是否含单号；409 按响应 `detail` 区分一致性断言与 `idempotency_in_flight`），错误速查新增 409 条目并置于 405 降级行之前；AC-8 行数预算基线随拆分按实际行数重算。
- 2.4.0（2026-12-09）：新增 `scripts/post_pr_report.sh` 与 Step 5.7——单槽发布报告（marker `[QA Agent] 🧪`，0/1/2 条分别新建/更新/更新首条并告警、`--archive-note`、`--dry-run`、`--self-check`、fail-loud），并在 Step 5 场景核验补 `--repo` 与 `resolvable/scope_check`（Issue #13406）。
- 2.3.7（2026-12-07）：`grape git-repo issues comments create` / `pulls comments create` 的 body 面校正为**三字段**——`body`（required string）、`allow_cross_issue`（boolean，可选）、`allow_platform_fallback`（boolean，可选），逐字对齐 0.3.4 live `--help` 实列；与 issue-cli 跨单留痕口径（409 条件式归因、按 `detail` 区分一致性断言与 `idempotency_in_flight`）对齐（Issue #13162）。

- 2.3.6（2026-12-07）：门禁入口改为**按仓探测**并区分「本仓脚本自测」与「被审目标仓门禁」——本仓 `scripts/run-checks.sh` 存在时随其进 CI，否则随本仓组成门禁；被审仓一律 ①`scripts/run-checks.sh` → ②`scripts/check-all.sh` → ③组成门禁（lint + check-arch + check-openapi-endpoints + 相关 pytest）→ ④`unobserved（仓库未声明机器门禁）`，不再把 `run-checks.sh` 当无条件唯一门禁；Step A0 worktree 分支同步该探测顺序，命令表见 `references/worktree-absent-fallback.md` §2.1（Issue #13145）。

- 2.3.5（2026-12-07）：新增 Step A0b `issue_comment` 判定阶梯（判据/字段/载体 schema 唯一定义处）——快判三元组 `(incoming_comment_id, head_sha, conclusion_fp)` + 7 字段键（`issue_or_pr` 统一命名，sha256 前 8 位），0–5 档顺序 self-echo → comment-replay → registration-receipt → echo → terminus → budget-exhausted；`terminus=true` 一律记 `reason=terminus`，预算档仅在 `terminus=false` 生效；**预算与读数统一到「串」作用域**（`receipts ≤ 2`、`terminus ≤ 1`），7 字段键只承担同义折叠不承担预算；串定义增纪元键 `chain_epoch`，放行例外重开时 `chain_epoch+1` 并重置该串预算；Step 6 收敛为唯一折叠出口（折叠轮零平台写），Step 7 记账 folded / reason / incoming_comment_id / key / chain_epoch / receipts / terminus；#248 只读重放按 `--page`/`--per_page` 分页拉全至 `has_more=false`（Issue #4819，基线 weekly-11-zhn@90d5c9f7）。
- 2.3.4（2026-12-07）：Issue 评论命令面归一为 **`grape git-repo issues comments create|list`**（组前缀不可省，顶层 `grape issues` 无 `comments` 子命令）；全仓同族 `skills/**/*.md` 裸简写清零，新增 `tests/check-issue-3262-qa-cli-bare-shorthand.sh` 零计数守卫并接入 `scripts/run-checks.sh`；drift 守卫新增 `missing-group-prefix` 硬门（锚定两族，无 baseline 豁免）；SKILL Prerequisites 补「命令写法自检」与顶层命令反例清单（Issue #4452）。
- 2.3.3（2026-12-07）：Step A0 新增「`issue_comment` 来件 · 跨副本派发回执幂等闸」——判定键 `(repo_key, issue_id, comment_id)`、本机账本 `../.qa_dispatch_seen/{repo_key}#{issue_id}#{comment_id}.json`、命中只记账不回执（`result_text` 记 `idempotent=true key=<sha8>`）、`[QA Agent]` 自署名免回、人类评论豁免不误杀；档序固定 幂等闸 → 指纹折叠闸 → 入口分派判据 A/B；附回归用例三则（双域同 comment_id / 自署名 / 人类评论不误杀）。纯本机文件、零平台写、不入库；跨副本治本属平台派发层，非本仓验收。version 2.3.2→2.3.3（Issue #4868）。
- 2.3.2（2026-12-07）：补 `issue_comment` 评论作者/人工指令/PR head 机械判定（Step A0）与「Agent 作者且无人工指令 → 只读核对 + 至多一条 `[qa-awaiting-human]` 幂等提示」短路段（Step 6b）；人工指令判定收口为**仅非 Agent 作者生效**并排除自身提示（堵住 Agent 报告含「修改/合并」导致短路段永不命中）；`grape git-repo issues comments list` 按信封态取 `.comments`（原 `sort_by` 直接作用于对象报 `Cannot index array with string`）；标记文件路径统一 `${PR_NUMBER}`；SKILL pending-review 硬规则同口径、version 2.3.2（Issue #4369）。
- 2.2.5（2026-12-01）：补「派生结果非空门禁」——文首与 Step A1 的派生片段在导出前加 `[ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || exit 1`，堵住 `REPO_FULL_NAME` 形如 `owner/`、`/repo`（含 `/` 但空段）时只告警仍导出空值、后续 `--owner ""`/`--repo ""` 退化的路径（QA 复测 LOW-2）；与 Prerequisites 第 3 项 ③ 同源。
- 2.2.4（2026-12-01）：`REPO_OWNER`/`REPO_NAME` 收口为「以 `REPO_FULL_NAME` 派生值为准」——文首不再把 `ACCOUNT` 当 owner，改以 `$REPO_FULL_NAME` 为仓库标识唯一权威；新增 bash + PowerShell 派生片段（派生源须为 `owner/repo` 形态 → 缺失/不自洽时覆盖并告警 → `export`）；Step A1 改为先派生再执行 `--owner/--repo`（派生结果自证 + `PR_NUMBER` 自检）；补 `$ACCOUNT` 仅作 actor、禁止当仓库 owner 传入（Issue #5037）。
