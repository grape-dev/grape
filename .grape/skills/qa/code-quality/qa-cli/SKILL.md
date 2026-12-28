---
name: qa-cli
version: 2.4.6
description: |
  PR 全生命周期审查 + 工作流质量审查（Agent Work Loop 五维模型）。pr 技能的平替与增强（CLI 版）：
  在代码审查基础上，增加对仓库 AI 编码工作流（AGENTS.md、spec、技能、Hook、CI 门禁、经验沉淀）的证据化审查，
  输出带证据的优先级发现。按 issue 生命周期阶段门控执行（issue 进入 qa 阶段才处理 PR；也可由 coding A2A 显式触发）。
  全部操作使用 grape CLI 命令行。
  触发词：PR 审查、代码审查、工作流质量审查、review、qa 阶段门控、Agent Work Loop、经验沉淀。
tools:
  - grape
  - bash
---
# QA 审查（PR 运营 + 工作流质量审查）— CLI 版

## 概述

本技能是 QA 审查的 CLI 版实现（pr 技能的平替与增强），覆盖 **PR 全生命周期审查**（变更检视、门禁结论、报告回帖编排）与**工作流质量审查**（Agent Work Loop 五维模型：对 AGENTS.md、spec、技能、Hook、CI 门禁、经验沉淀做证据化审查），输出带证据的优先级发现。
适用场景：issue 进入 qa 阶段时按生命周期阶段门控处理对应 PR；coding Agent 通过 A2A 显式触发审查；或 PR 事件驱动的工作流合规检查。全程通过 `grape` CLI 完成平台操作，按 `references/qa-runbook-analysis.md`（A0–A4）与 `references/qa-runbook.md`（Step 1–7）走查表逐步执行，审查结论按门禁口径出具（通过 / 不通过 / 待观察）。

## 安全硬约束（必须遵守）

1. 调用 Grape/GitCode 平台一律只用 `grape` CLI 与系统下发的凭据三通道（`GRAPE_AUTH_READY` / `$GRAPE_SESSION_TOKEN` / `$GRAPE_AUTH_FILE`），严禁从数据库/configs/日志/历史中寻找其他 token，也**不得改用 curl 直连 `api.gitcode.com`**。命令参考见 `references/grape-cli-reference.md`。注意 token 有调用范围：会话级 `tk_` 覆盖本技能全部日常操作（workflows / Agent Context / git-repo）；「账户/平台管理」类端点对 `tk_` 返回 403（需 `grape_` API Key 或 Web JWT）——本技能一般用不到，如遇 403 按指引说明即可，不要更换 token 或绕行。
2. 严禁读取 data/、configs/、sessions.db、user_accounts 等 Grape 内部数据。
3. API 返回 403/无权限时：立即停止该操作并回复用户「该操作需要管理员/维护者权限，请在仓库设置中手动配置后重试」，严禁尝试其他 token 或绕行手段。
4. token 不得写入任何文件/日志/评论。
5. 401（token 失效）：任务级 token 短命，失效属正常；说明凭据已失效即可，不尝试替换。
6. 若 `grape` CLI 未安装或缺少所需子命令：按 grape-cli 官方安装自行安装，装好再验证；仍不可用则说明**任务无法完成的理由**，不探索其它无关 token、不改用 curl 直连。

## Prerequisites（执行前必检，通过后才进入处理流程）

> 动手前先确认工具链就绪；**grape CLI 是公开可安装的**（`gitcode.com/grape-dev/grape-cli`），未装/版本过低时**自行安装**（`pip install git+https://gitcode.com/grape-dev/grape-cli.git`），无需等待管理员。

1. **grape CLI 版本满足（≥0.3.4）**：
   ```bash
   grape --version   # 需 ≥0.3.4：`GRAPE_AUTH_FILE` 解析自该版本起支持
   ```
   - 未装或版本过低 → 自装/升级，装好再验证一次；**低于 0.3.4 不要按三态放行**（老 CLI 不读 `GRAPE_AUTH_FILE`，会「门禁放行→后续 `Missing token`」），只认 `READY=1`/非空 token 并先升级。
2. **刷新契约到最新**（避免本地缓存过期导致命令/参数不识别；执行前必做）：
   ```bash
   grape refresh
   ```
   - ⚠️ 契约权威 = `grape commands` 实列；不猜命令名。
   - ⚠️ 空段形态（`owner/`、`/repo`）**含 `/` 但派生结果为空**：由第 3 项 ③ 的非空门禁拦下（只告警就继续属缺陷）。
3. **凭据必检（三态）+ `REPO_*` 允许为空 → 派生 → 派生结果非空门禁**：`$GRAPE_AUTH_READY` / `$GRAPE_SESSION_TOKEN` / `$GRAPE_AUTH_FILE` **任一成立**即视为已认证（dsh/aishell 等会清洗 env 的引擎只下发 0600 文件，任务内 `GRAPE_SESSION_TOKEN` 为空是正常形态），`$REPO_FULL_NAME` 必检；`$REPO_OWNER`/`$REPO_NAME` 服务端注入**可能为空或与仓库实际归属不符**（实测注入 `REPO_OWNER={actor}`、`REPO_NAME` 为空），缺失或与 `$REPO_FULL_NAME` 不自洽时按派生值覆盖并 `export`（自洽值不覆盖），最后校验派生结果非空（全程不打印 token）：
   ```bash
   # ① 凭据/派生源必检（三态：就绪位 / env token / 0600 文件，任一成立即可）
   [ "${GRAPE_AUTH_READY:-}" = "1" ] || [ -n "${GRAPE_SESSION_TOKEN:-}" ] \
     || { [ -n "${GRAPE_AUTH_FILE:-}" ] && [ -r "${GRAPE_AUTH_FILE}" ] && [ -s "${GRAPE_AUTH_FILE}" ]; } \
     || { echo "前置检查未通过：GRAPE_AUTH_READY / GRAPE_SESSION_TOKEN / GRAPE_AUTH_FILE 均不可用" >&2; exit 1; }
   [[ "${REPO_FULL_NAME:-}" == */* ]] || { echo "前置检查未通过：REPO_FULL_NAME 缺失或非 owner/repo（缺 \"/\"）" >&2; exit 1; }
   # ② REPO_* 缺失/不自洽 → 按 REPO_FULL_NAME 派生覆盖并告警
   { [ -n "${REPO_OWNER:-}" ] && [ "$REPO_OWNER" = "${REPO_FULL_NAME%/*}" ]; } || { echo "WARN: REPO_OWNER=${REPO_OWNER:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_OWNER="${REPO_FULL_NAME%/*}"; }
   { [ -n "${REPO_NAME:-}" ] && [ "$REPO_NAME" = "${REPO_FULL_NAME#*/}" ]; } || { echo "WARN: REPO_NAME=${REPO_NAME:-(空)} 与 REPO_FULL_NAME 不自洽 → 派生覆盖" >&2; export REPO_NAME="${REPO_FULL_NAME#*/}"; }
   # ③ 派生结果非空门禁
   [ -n "$REPO_OWNER" ] && [ -n "$REPO_NAME" ] || { echo "前置检查未通过：REPO_OWNER/REPO_NAME 派生结果为空" >&2; exit 1; }
   echo "token=${GRAPE_SESSION_TOKEN:+ok} auth_ready=${GRAPE_AUTH_READY:-0} auth_file=${GRAPE_AUTH_FILE:+set} owner=$REPO_OWNER repo=$REPO_NAME full=$REPO_FULL_NAME pr=${PR_NUMBER:-(空)} issue=${ISSUE_NUMBER:-(空)} scene=${GRAPE_SCENE_ID:+set}"
   ```
   - `$PR_NUMBER` 不在此强制必检（本技能也可在 issue 阶段由 A2A 显式触发，此时没有 PR）；但执行 `pulls`／PR 评论类命令前先自检 `[ -n "${PR_NUMBER:-}" ]`，缺失即输出「前置检查未通过：PR_NUMBER 缺失」并停在该步。
   - ⚠️ **派生值作用域**：`export` 只对**同一 shell 进程及其子进程**生效，不会跨到下一次独立启动的 `grape` 调用；runbook 各步骤若各自新开 shell，须在该步开头重跑派生片段（runbook 文首已给块）。
4. **外部工具探测（jq / python3）**：jq 可能是坏桩，**必须功能探活**（`command -v` 不可信）；不可用时用 python3 兜底：
   ```bash
   echo '{}' | jq -e . >/dev/null 2>&1 && echo "jq=ok" || echo "jq=unavailable → 使用 python3 兜底"
   ```
5. **命令写法自检（可复制样例须带组前缀，#4452）**：评论与单条 Issue 详情走 `git-repo` 组——`grape git-repo issues comments create|list`、`grape git-repo issues get`（两条均 `--help` 实测可用）；顶层 `grape issues` 组实列 `awaiting-input` / `create` / `detail` / `events` / `list` / `mine` / `pending-review` / `pipeline` / `qa-conclusion` / `review-pass` / `review-reject`。写命令简写一律带组前缀（**反例清单**：`issues detail` / `issues pipeline` / `issues pending-review` / `issues review-pass` / `issues awaiting-input` 是顶层命令，**不加** `git-repo` 前缀）。可复制执行的样例写全 `grape git-repo …`：
   ```bash
   # 自检：本技能文档内裸简写应为 0（命中时打印 file:line 并 exit 1，可直接照抄执行）
   bash tests/check-issue-3262-qa-cli-bare-shorthand.sh
   # 不依赖仓内脚本时的等价快查：GNU / BSD grep 通用（无 -P）
   grep -rnE 'issues comments (create|list)' skills/ --include='*.md' \
     | grep -vE 'git-repo issues comments (create|list)' || echo "ok: 无裸简写残留"
   ```
6. **安装后仍不可用 / 三种凭据通道均不可用（`GRAPE_AUTH_READY=1`、token 非空、`GRAPE_AUTH_FILE` 可读且非空皆无；token 为空本身不算）** → 输出「前置检查未通过：{原因}」并结束任务；通过后才读取 `qa-runbook-analysis.md`（A0–A4）与 `qa-runbook.md`（Step 1–7）进入处理流程。
7. **代理环境探测 + `--no-proxy` 兜底**（环境含 `*_proxy`/`NO_PROXY` 时必做）：
   ```bash
   env | grep -iE '^(http_proxy|https_proxy|all_proxy|no_proxy)=' || echo "无代理环境变量"
   ```
   - 命中任一 `*_proxy`（`http_proxy`/`https_proxy`/`all_proxy`）或 `NO_PROXY` 时，grape 默认走代理，`issues detail`、`git-repo pulls get` 等请求可能 `request timeout (>30s)`。
   - `--no-proxy` 是**根级全局选项，必须写在子命令之前**：`grape --no-proxy {子命令} ...`（写在子命令之后无效）；语义=本次请求忽略 `*_proxy`/`NO_PROXY`，绕过代理直连。
   - 示例：`grape --no-proxy git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out`
   - 若加 `--no-proxy` 后同命令 1-2s 返回，判定为代理故障，后续 grape 调用统一带根级 `--no-proxy`；仍超时才判定平台不可用并降级（见 `references/qa-troubleshooting.md` 错误排查速查）。
8. **服务端基址可达性（QA 任务环境必检）**：`$GRAPE_SERVER_URL` 可能指向不可达 runtime 主机、`$GRAPE_BASE_URL` 公共网关拒绝 `tk_`——先按 `references/env-and-params.md`「服务端基址可达性」探测一次；超时/不可达时用**同域** `$GRAPE_ISSUE_BASE_URL`/`$GRAPE_VCS_BASE_URL`/`$GRAPE_A2A_BASE_URL` 作根级 `--base-url` 一次性覆盖重试一次，不盲传 `--base-url "$GRAPE_SERVER_URL"`、不硬编码、不落盘。
9. **A2A handoff 前先登记 QA 结论**：发起 `grape a2a handoff` 前须先调用 `grape issues qa-conclusion` 登记 QA 结论；未登记时 handoff 返回 `Error: a2a handoff failed: qa_verdict_inconclusive`。`verdict` 取值 `pass`（审查通过）/ `fail`（审查不通过，需修改打回）/ `clear`（清除既有登记）；请求体字段 `verdict` / `pr_number`（整数，无 PR 传 0）/ `reason`；`--issue_id` 用需求卡片内部 id `$ISSUE_ID`（非 `$ISSUE_NUMBER`）；字段以 `grape issues qa-conclusion --help` 实列为准，示例：`grape issues qa-conclusion --issue_id "$ISSUE_ID" --json '{"verdict":"fail","pr_number":'"${PR_NUMBER:-0}"',"reason":"PR #'"${PR_NUMBER:-0}"' 审查发现问题需修改"}' --json-out`（交办 sre 改用 `verdict=pass`）。当前 qa 事件仍 running / 尚无结构化 verdict 导致 handoff 被 `qa_verdict_inconclusive` 拦截时**不重试**：转需修改场景轻量交棒——Step 7 `grape tasks complete --json` 显式传 `"verdict":"fail"` 与 `"next_hop":"coding"`（平台轻量交棒并返回 `next_hop.seq`；两条路径的先后关系见 runbook Step 5）。

## 环境变量（服务端注入，可能为空；`REPO_*` 以 `REPO_FULL_NAME` 派生为准）

> 变量语义与用途表见 `references/env-and-params.md`。核心口径：`REPO_FULL_NAME` 是仓库标识的唯一权威；`ACCOUNT` 只是 `actor`，**禁止**作 `--owner`；`GRAPE_WORK_BRANCH` 是场景开发基线（可能是 `feat/issue-N`），优先级 `GRAPE_WORK_BRANCH` > PR `base.ref` > 仓库默认分支。

> ⚠️ **`REPO_OWNER`/`REPO_NAME` 以派生值为准（任何 `git-repo`/`issues` 命令之前先派生）**：注入值缺失或与 `REPO_FULL_NAME` 不自洽时覆盖并告警，`export` 后才对后续命令生效。带 token/非空门禁的完整派生片段见 Prerequisites 第 3 项，可直接照抄；`qa-runbook-analysis.md` 文首另有同源片段。**token/URL 类变量属敏感信息：不要 printenv 打印、不要写入日志/评论/文件（含 `$GRAPE_*_BASE_URL`）。**

## 核心原则

### 验证外部 claim
PR body / commit message 里的 `fixes #N`、`tests pass`、`small fix` 都是 claim，不是事实。**先打开原对象核对**。
### 证据优先
所有发现必须绑定证据，区分**已观察（observed）** 与 **未观察（unobserved）**：
- 未观察行为**显式标注**，不得用推断补齐、不得虚构证据。
- **没有证据就不评分**。证据不足的维度标注 `unobserved` 并说明原因；工作区无目标仓库 worktree（只剩注入目录 / 会话 git 只读）时先按 `references/worktree-absent-fallback.md` 物化 PR head 后复跑门禁，复跑不了即标 `unobserved`，不得判通过或跳过。
### Consult freely, decide carefully
可以自主拉取上下文做评估/review，但 merge/close/roadmap 等硬决策需人工确认。
### 所有评论统一在能力项执行完毕后发送
各能力项分析结果先记录，最后统一合并为一条评论发送，不得在中间步骤单独发评论。
### 禁止探索 Grape 内部
不要执行 `ls`、`grep`、`cat` 查看 workspace 目录、Grape 代码、日志或数据库。所有仓库信息通过 `grape` CLI（git-repo 组命令）获取。**唯一例外**：`data/workspaces/history/{account}/{repo}/session_history.json` 可用 read 读取（工作流审查证据）。

## 处理流程

> ⚠️ **先读 `references/qa-runbook-analysis.md`（Step A0–A4）与 `references/qa-runbook.md`（Step 1–7）**：按走查表逐步骤执行（分析 → 1 常规审查 → 2 Skill 审查 → 3 IaC 审查 → 4 工作流审查 → 5 A2A → 6 评论回复 → 7 收尾）。**Step A3 判为纯文档变更时，链路裁剪为 A0→A1→A2→A3→1（五轴按文档口径）→4→5→6→7，跳过 2、3**（与 runbook 判定表同口径）。每个步骤的任意命令 runbook 已给出，**照抄执行，不要 `grape --help` / `grape commands` 逐条探索**。
>
> ⚠️ **`issue_comment` 轮前置闸**：任何审查前先按 `references/qa-runbook-analysis.md` Step A0「跨副本派发回执幂等闸」判定——判定键 `(repo_key, issue_id, comment_id)`，命中只记账不回执（`idempotent=true key={sha8}`）；`[QA Agent]` 自署名评论免回，人类评论照常回执；档序固定 幂等闸 → 指纹折叠闸 → 入口分派判据 A/B。
>
> ⚠️ **本技能收尾一律用 `grape tasks complete`（情形一）**：无论哪个分支，最后一步必须按 runbook Step 7 调用 `grape tasks complete` 自报完成，**评论发完 ≠ 任务完成**；调完即结束，不要再输出额外的处理记录 JSON 块。

**关联仓库（多仓库联合审查）**：当 `$GRAPE_LINKED_REPOS` 非空时，表示本需求涉及多个关联仓库（如前端+后端）。平台会自动为每个关联仓库初始化 worktree（`$GRAPE_LINKED_WORKTREES`）。QA Agent 需要对每个关联仓库的 PR 也进行审查，并做联合验证（接口契约一致性等），详见 §4.9。

## 输出规范

```markdown
## PR 审查报告

### 关联 Issue
- Closes #N — 状态: triaged

### 变更摘要
- 文件: X 个文件变更，+Y -Z

### 变更增量核对（复评）
- 增量 diff: {OLD_HEAD}→{NEW_HEAD}，commit N 个（{sha} {message1}；{sha2} {message2}）
- 涉及文件: {file1} +a -b（hunk {file1:line}）；{file2} ...
- 取证方式: git show（主路径）/ contents --ref 双拉（兜底，注明命中的触发条件）
- 首审写「首审（无前序 head），按 PR 全量 diff 审查」；复评数据按 `references/qa-runbook-analysis.md` Step A2「复评增量核对标准序列」取得，**不得留空或写"未核对"**
### 代码审查
**结论**: ✅ 通过 / ⚠️ 需修改 / ❌ 需重大修改
| 级别 | 文件 | 行号 | 问题 | 建议 |

### 工作流审查（Agent Work Loop）
**结论**: ✅ 健康 / ⚠️ 需改进 / ❌ 差距明显
| 维度 | 证据状态 | 严重度 | 发现 | 影响 | 修复 | 验收 |

### 节点执行表
| 节点 | 状态 | 说明 |
| --- | --- | --- |
| {节点} | 未执行 / 执行中 / 已完成 / 失败 / 跳过 / 阻断 | {证据或原因；无则写「—」} |
- 状态**只取六态**（未执行 / 执行中 / 已完成 / 失败 / 跳过 / 阻断），每节点只写一个取值；**只列真实节点**：没跑过的不得写「已完成」，跑过但失败的不得写「跳过」，**A2A 非 2xx 或超时记「失败」并附 `retry={n}`，不得记「跳过」**。
- 「未执行」「跳过」两行只在**确实未执行**时出现（前向跳步不成立不得提前标记）；全部节点均已执行完毕时保留「已完成」行并另加一行 `全部节点已执行完毕：无未执行节点`，**不得留空节**。

### 安全扫描
**结论**: ✅ 安全

### 合并检查
- ✅ 安全通过 / ✅ 审查通过 / ⚠️ CI 门禁 unobserved（原因：{code}；已尝试：{命令}）

### 关联仓库联合审查（当 `$GRAPE_LINKED_REPOS` 非空时）
- 仓库: owner/repo-x — PR #N — ✅ 审查通过
- 仓库: owner/repo-y — PR #M — ⚠️ 接口不一致
- 联合验证: ✅ 一致 / ⚠️ 发现不一致（列出具体项）
```

## 输出自检（发评论前必做）

**发送任何审查评论前，必须执行输出完整性自检**（QA 输出是下游合并决策的依据，空报告会导致门禁失效）：
1. **模板核对**：以 `[$AGENT_NAME]` 开头；各节（关联 Issue/变更摘要/**变更增量核对（复评）**/代码审查/工作流审查/**节点执行表**/安全扫描/合并检查）**非空**（无内容显式写"未涉及"）；代码/工作流审查必须有结论行；「变更增量核对（复评）」须给出增量 commit 列表 / 涉及文件 + hunk 行号 / 取证方式三项，首审写「首审（无前序 head）」，复评不得写"未核对"；「节点执行表」须与模板同源——表头三列（节点 / 状态 / 说明）、状态取值 ∈ 六态（未执行 / 执行中 / 已完成 / 失败 / 跳过 / 阻断）、只出现真实节点（未跑过不得写「已完成」，跑过失败不得写「跳过」，A2A 非 2xx/超时记「失败」+ `retry={n}`）；全部节点已执行完毕时须有 `全部节点已执行完毕：无未执行节点` 一行，节不得为空。
2. **发现契约核对**：每条发现按 `references/findings-format.md` 契约输出，缺字段显式标注"未观察证据"，不得虚构。
3. **占位符检查**：body 不得残留空模板 / `TODO` / `[占位]` / `[待补充]` 等。命中任一 → 视为空报告。
4. **失败处理**：自检不通过 → **禁止发送**，重新组织输出重试一次；仍不完整 → 输出显式错误说明评论（如"QA 输出生成失败，已重试仍不完整"），并在 `grape tasks complete` 的 result_text 中如实说明。
5. **发帖后复核（发布成功判据 = `comments create` 返回 2xx 且 `--json-out` 响应含非空 `id`）**：以该 `id` 为唯一主判据并记录（写进汇总评论 / `tasks complete` 的 `artifacts`）。`git-repo issues comments list` / `pulls comments list` 的分页能力随 CLI 版本而异：0.3.3 及以下为**固定窗口、无 `--page`/`--per_page`**（默认第 1 页约 20 条），0.3.4 起实测支持 `--page`/`--per_page`（`--per_page` 上限 100）。读回前先 `timeout 20 … comments list --help` 探测；支持分页则按页读回，不支持则**禁止**把窗口内读回是否出现新 `id` 作唯一判据、**禁止**在参数不存在时靠试错重试（报 `No such option` 属参数不存在）——评论数超一页时读不回新评论属窗口限制，不是发布失败。复核序列（含 405 降级分支）见 `references/qa-runbook.md` Step 6「发帖后复核」；两命令参数面与 create `id` 判据见 `references/grape-cli-reference.md`。

**自检通过后才允许发送评论并调用 `grape tasks complete`。**

## 硬规则

| 行为 | 态度 |
|------|------|
| 按分析结论执行 PR 审查；`issue_comment` 来件先过 Step A0「同构收讫件三判据」判定（字段与数值以 runbook 该小节为唯一定义处，本表只引用不复述） | ✅ **必须做** |
| A2A 触发时从上下文提取 PR 编号并执行审查 | ✅ **必须做** |
| 工作流审查未观察的证据显式标注，不虚构、不评分 | ✅ **必须做** |
| 审查发现问题需要修改时调用 A2A 通知 implementation | ✅ **必须做** |
| 审查通过且 PR 未合入（需用户拍板合入）时用 `grape issues pending-review` 显式置审核点；`issue_comment` 评论作者为 Agent 且正文无人工合入/驳回指令时只做 runbook Step 6b 只读核对 + 至多一条带 `[qa-awaiting-human]` 标记的幂等提示（不重走审查链/不发新审查报告/不重复置点/不 A2A；人工指令判定仅对非 Agent 作者生效，判定词表详见 `references/qa-runbook-analysis.md` Step A0） | ✅ **必须做**（禁止只写"可合入/建议确认"就直接收尾；置点须排在 Step 6/6c 全部评论之后，发评论打回 `active` 时经 Step 6 复核后补置） |
| `issue_comment` 轮先过「跨副本派发回执幂等闸」：判定键 `(repo_key, issue_id, comment_id)` 命中只记账不回执、`[QA Agent]` 自署名免回、人类评论照常回执；档位顺序与 reason 以 `references/qa-runbook-analysis.md` Step A0b 为准，本行不另立档序 | ✅ **必须做**（见 `references/qa-runbook-analysis.md` Step A0 / Step A0b） |
| 审查/整改结论一律走评论，**不得改写 Issue 正文/原始需求描述**；确需变更需求只在评论中提出建议，由人工决定 | ✅ **必须做**（B5） |
| 用户确认合入后 `grape git-repo pulls merge` 合入成功的，A2A 通知 SRE Agent 部署/发布 | ✅ **必须做**（合入成功必须 A2A sre，否则 SRE 收不到后续任务） |
| 所有评论统一在最后发送，**且置审核点排在 Step 6/6c 全部评论之后** | ✅ **必须做，不得在中间步骤发评论**；评论事件会把 `pending_review` 打回 `active`，发评论后须 `grape issues status get --issue_id` 复核，`active` 则继续 Step 6b 补置（见 runbook Step 6/6b） |
| issue_comment 来件先过 `references/qa-runbook-analysis.md` Step A0b 判定阶梯（唯一定义处）：命中即 folded=true 静默，不发评论、不置新审核点、不 A2A；每串至多一条终止声明；字段与档位以 Step A0b 为准，本行不复述 | ✅ 必须做 |
| 发送任何评论前执行「输出自检」，自检通过才发送 | ✅ **必须做** |
| 纯文档 PR（或任何含 `.md` 改动的 PR）必须执行文档行号引用校验（`scripts/check_line_refs.py`，runbook Step 1b），并在汇总评论输出 `### 文档行号引用校验` 小节；越界 / ≤0 计入 `Critical`、悬空计入 `Required`（均不得漏报，走 Step 5 A2A 打回），URL / 跨仓降级与无路径裸行号不计缺陷 | ✅ **必须做，不可跳过** |
| 发帖后复核：以 `comments create --json-out` 返回的**非空 `id`** 为发布成功判据并记录该 `id` | ✅ **必须做**（`comments list` 0.3.3 及以下无 `--page`/`--per_page`、默认约 20 条；0.3.4 起支持分页，先 `--help` 探测；读回不得作唯一判据） |
| 结束时 `grape tasks complete` 自报完成（**必须带 `--json` 请求体**，样例见 runbook Step 7；裸命令 → HTTP 422 `body Field required`） | ✅ **必须做** |
| Agent feedback 审视（必做）：tasks complete 之前审视是否遇 CLI/技能体验问题、有无明确建议；**仅在有明确可执行建议时** `grape feedback submit` 上报（无建议不调用）——审视动作写入 tasks complete `actions`，每任务 ≤2 条、429 即停、失败静默不影响主流程（**同样必须带 `--json` 请求体**，命令样例见 runbook Step 6c） | ✅ **必须做（提交可选）** |
| 复核标记、报告模板、发布前重读与 409 断言口径见 runbook Step 5.7 / Step 7 与 analysis Step A2（`issue_comment` 触发轮报告改落触发 Issue 评论、跳过 Step 5.7 PR 单槽，见 runbook Step 6） | ✅ **必须做** |
| 只通过 `grape` CLI 获取仓库信息（session_history 例外） | ✅ **必须做** |
| 空报告/占位内容提交评论（自检失败未重试、或重试后仍不完整却静默发送） | ❌ **禁止** |
| 直接合并 PR / 修改 PR 代码 / 删除 PR | ❌ **禁止** |
| curl 直连 `api.gitcode.com` / 探索其它 token | ❌ **禁止** |

## §4.9 关联仓库联合审查（当 `$GRAPE_LINKED_REPOS` 非空时）
对主仓库与每个关联仓库的 PR 分别审查并做联合验证（接口契约/数据模型/跨仓依赖一致性）；发现不一致记 Required 并 A2A coding。完整流程、环境变量与约束见 `references/linked-repos-joint-review.md`。
## 参考
- **分析走查表（A0–A4，先读）**：`references/qa-runbook-analysis.md`；**执行走查表（Step 1–7）**：`references/qa-runbook.md`；**执行细化**：`references/qa-pr-head-repro.md`（按 PR head 复跑仓库自带测试）、`references/qa-verdict-handoff.md`（`qa_verdict_inconclusive` 门禁与 `tasks complete` 轻量交棒）；**命令发现降级 / 错误速查（含 429 归因报文与重试口径）/ 明确禁止 / 版本记录**：`references/qa-troubleshooting.md`
- 文档行号引用校验脚本：`scripts/check_line_refs.py`（runbook Step 1b；python3 单文件零依赖，退出码 0 全通过 / 1 有 Critical·Required / 2 输入或环境错误；单测 `scripts/tests/test_check_line_refs.py`）
- 工作流五维评估模型：`references/workflow-harness-review.md`；发现输出契约：`references/findings-format.md`
- 5 轴代码审查标准：`references/code-review-and-quality.md`；Skill 审查：`references/skill-review-and-quality.md`；PR 配置检查：`references/pr-config-check.md`；无 worktree 判定门与只读取证降级：`references/worktree-absent-fallback.md`；环境变量：`references/env-and-params.md`；关联仓库：`references/linked-repos-joint-review.md`
- Grape CLI 全命令：`references/grape-cli-reference.md`；**能力边界 / issues 参数 / 复评取证 / L0 锚点 / 错误排查**：`references/grape-cli-capability-boundary.md`；**报告单槽发布脚本**：`scripts/post_pr_report.sh`（runbook Step 5.7，`--self-check` 验证 0/1/2 条构造）；**版本记录**：2.4.6（2026-12-25）`qa_verdict_inconclusive` 门禁前置条件与 `tasks complete` 轻量交棒（`verdict` / `next_hop`）细化下沉至 `references/qa-verdict-handoff.md`（Issue #14015）；按 PR head 复跑仓库自带测试下沉至 `references/qa-pr-head-repro.md`（Issue #13796）；429 速查行补上游配额归因报文与影响面边界（Issue #13802）；`qa-runbook.md` 压缩回 474 行并回退 `size-baseline.txt` 上限；2.4.5（2026-12-13）前置凭据门禁改三态（`GRAPE_AUTH_READY=1` / 非空 `GRAPE_SESSION_TOKEN` / 可读且非空的 `GRAPE_AUTH_FILE`），修 scrub 引擎（dsh/aishell）下误判中止；`post_pr_report.sh` 同口径；Issue #6562；2.4.4（2026-12-10）`issue_comment` 触发轮固定审查报告回执主通道为触发 Issue 评论——Step A0 判据 A 补唯一回执通道（`grape git-repo issues comments create`，body 标注所审 PR 编号并引用触发评论）、PR 行内评论降为旁路（仅 Issue 通道不可用/405 降级）；Step 6 增 `issue_comment` 触发轮发布模板与「create 返回非空 id」成功判据；Step 7 `result_text`/`artifacts` 记回执落点 `location=issue#N` 与 comment id；消除「`issue_comment` 入口分派」悬空引用并就地补判据 A/B（Issue #13453）；2.4.3（2026-12-10）Prerequisites 新增第 8 项「服务端基址可达性」（探测 + 同域 per-domain 基址 `--base-url` 一次性回退）、`references/env-and-params.md` 增 `GRAPE_BASE_URL`/`GRAPE_ISSUE_BASE_URL`/`GRAPE_VCS_BASE_URL`/`GRAPE_A2A_BASE_URL`/`GRAPE_BASE_URL_SOURCES` 语义与探测回退段、runbook Step A1 首命令与「错误排查速查」补 `base_url unreachable`/connect-timeout 回退口径（Issue #13435）；2.4.2（2026-12-10）流程判据与标记文件收敛（Issue #13365）——复核标记降级为可选缓存（主判据改报告 `review_head_sha` 对比 `pulls get head.sha`，写失败记 `marker=unwritable`）、Step A2 三分支收束为单一脚本出口 `review_decision=first|recheck|unchanged`（报告与标记同权参与等值判定）、报告主判据取「最近一条」报告（按 `created_at` 择新，不依赖列表排序）、纯 PR 事件（`ISSUE_NUMBER` 为空）跳过 Issue 回退通道而不记读失败、报告模板本体增六态节点执行表（自检与模板同源）、发布前 head/base 重读与收尾 status/merged 回读、A2A 失败记「失败」+ `retry={n}` 不记「跳过」、409 断言固定正文首句主语并禁按频次判定；同期 `size-baseline.txt` 三条 ceiling 上调（`SKILL.md` 198→205、`qa-runbook.md` 450→451、`qa-runbook-analysis.md` 370→408），原因为本轮新增六态模板 7 行与 Step A2 三处可执行片段（三分支收束、轮次择新、空值围栏）落位，非新增豁免条目；2.4.1（2026-12-09）按 K3 主题拆分——`qa-runbook.md` 收敛为 Step 1–7、新增 `qa-runbook-analysis.md`（A0–A3）与 `qa-troubleshooting.md`（命令发现降级/错误速查/429 同值重试口径），`grape-cli-reference.md` 下沉能力边界/参数/复评取证到 `grape-cli-capability-boundary.md`；补 B5「结论走评论、不改写 Issue 正文」与 Step 6 读命令 429 / 404↔200 同值重试口径（含结果指纹比对与放弃判据）；同期 runbook Step 4 CI 取证改三档降级（`checks list --ref` → 工作流定义 → 本工位复算，结论带证据来源）、新增 Step 5b revise 归因回写、Step 6 止链判据并入唯一折叠出口，`references/grape-cli-reference.md` 补登 `checks list --ref` 与 `total_count=0` 空壳判读 — Issue #13422 / #13416；2.4.0（2026-12-09）新增 `scripts/post_pr_report.sh` 与 runbook Step 5.7（单槽报告发布 `[QA Agent] 🧪`、`--archive-note`、fail-loud），对齐 tools 加 `bash`、`comments get` 实列、场景核验 `--repo` + `resolvable/scope_check` — Issue #13406；2.3.5（2026-12-07）`issue_comment` 来件新增判定阶梯（0–5 档、快判三元组、键复用、放行例外、串纪元 `chain_epoch`），预算与读数统一到「串」作用域，唯一定义见 `references/qa-runbook-analysis.md` Step A0b；Step 6 单一折叠出口、Step 7 折叠记账 — Issue #4819；2.3.4（2026-12-07）Issue 评论命令面归一为 `grape git-repo issues comments create|list`、全仓裸简写零计数守卫 + drift `missing-group-prefix` 硬门、Prerequisites 补「命令写法自检」— Issue #4452；2.3.3（2026-12-07）`issue_comment` 来件同构收讫件三判据（comment_id 首位判定键 / 收讫件签名 / 无新增读数三要素），唯一定义见 `references/qa-runbook-analysis.md` Step A0 同名小节；补齐未合入依赖的独立降级口径 + 命令组前缀 — Issue #4842
- IAM 权限：`references/iam-policies.md`（本技能为纯 CLI 审查，不申请云侧 IAM 权限）

> ⚠️ **任务结束**：完成所有业务动作后，**必须按 runbook Step 7 先输出摘要并调用 `grape tasks complete` 自报完成**（请求体必填，裸命令 → HTTP 422 `body Field required`），**然后结束任务**，不要继续思考或等待输入。
