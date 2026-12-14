# grape-architecture-guardian 执行走查表（runbook）

> 目的：把 PR 架构守护门禁审查的每一步 + 确切命令固化，Agent 照着执行、不查 `--help` 探索。
> 环境变量直接使用：`$REPO_OWNER` / `$REPO_NAME` / `$REPO_FULL_NAME` / `$ISSUE_NUMBER` / `$PR_NUMBER` / `$GRAPE_ISSUE_ID` / `$GRAPE_PR_TICKET_ID` / `$GRAPE_SCENE_ID` / `$BOT_USERNAME`（`$GRAPE_PR_TICKET_ID` 仅 PR 无关联 Issue 场景注入）。
> ⚠️ Issue #528：PR 订阅场景（PR 无关联 Issue）`$ISSUE_NUMBER` 与 `$GRAPE_ISSUE_ID` 均**不注入**，只注入 `$GRAPE_PR_TICKET_ID`（形如 `pr_<pr_num>_<scene>`，API 亦可传 `#pr_` 前缀形式）与纯数字 `$PR_NUMBER`——按 Issue number 的步骤（`issues detail` 等）跳过，结论改走 PR 评论回帖。**Medium 级置审核点例外**：`issues pending-review` 用 `--issue_id "$PR_NUMBER"`（CLI 0.3.4 收纯数字，服务端按会话任务解析为 PR 票据落库；非 CLI 可用 `$GRAPE_PR_TICKET_ID`，Issue #3593/#5246/#6197），Step 4b 不得跳过；服务端不支持时的替代入口见 Step 4b。
> **评论前缀硬规**：审查报告 body 一律以 `[QA Agent]` 开头。
> ⚠️ **纯审查**：全程只读（拉取材料 + 3 脚本）+ PR 评论发布；禁 git 写操作 / 合并 / 改文件。

### Step 0 · 前置 + 读任务上下文（必须最先）

```bash
grape tasks current --json-out
grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
grape events detail --seq {seq} --json-out        # 读前序 A2A payload，取 pr_number/context
```

- `$PR_NUMBER` 未注入/非纯数字时，回落 `grape events detail --seq {seq}` payload（顶层 `pr_number` → `pull_request.number|iid` → `merge_request.number|iid` → `object_attributes.noteable_iid`（Note Hook on MR）→ `object_attributes.iid`（仅非 `note_hook_pr`）→ PR URL）；仍缺 → `grape git-repo pulls list --owner "$REPO_OWNER" --repo "$REPO_NAME" --state open --json-out` 找待审 PR，无法确定 → 评论说明并收尾（next_step=reply_comment）。
- **先读 `references/grape-architecture-rules.md`**（7 Gate 检查项唯一依据）+ `references/known-config-values.md`（已知数值注册表）。

### Step 1 · 拉取 PR 审查材料（必做，全只读）

```bash
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out       # 元信息 + head/base/sha
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out     # 变更清单 + patch diff
grape git-repo commits --owner "$REPO_OWNER" --repo "$REPO_NAME" --json-out                                # commit message（按 head sha 对照）
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out  # 已有评论（防重复报告）
```

- 解析 PR 元数据：PR 编号、head sha 前 8 位、base 分支（判定模式：main=A 生产基线 / dev=B 开发基线 / weekly-xx=C 迭代基线 / feat-xx=D 功能分支）、变更量（文件数/±行数）。
- 新增文件需全文核查时：`grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path "{path}" --ref "{head_sha}" --raw`。
- 变更 >100 文件或 >1000 行 → 按 `agents/grape-architecture-auditor.md` 委派子审计（跑 3 脚本 + 逐条对照规则），主上下文只汇总结论。
- 已有同轮报告评论（`[QA Agent]` 前缀且对应最新 head sha）→ 不重复发布，直接收尾。

### Step 2 · 运行 3 只读脚本取证（必做）

```bash
SKILL_DIR=".grape/skills/qa/ai-coding-review/grape-architecture-guardian"   # 本技能在仓库中的目录
REPO_PATH="."                                                              # 审查对象仓库（当前 worktree 或克隆路径）

python3 "$SKILL_DIR/scripts/repo_inventory.py" "$REPO_PATH" --json            # 技术栈盘点（确定适用 Gate）
python3 "$SKILL_DIR/scripts/magic_number_audit.py" "$REPO_PATH" --min-severity medium   # 无来源配置数值扫描
python3 "$SKILL_DIR/scripts/grape_constraint_check.py" "$REPO_PATH" --json    # Grape 特有约束检查
```

- 脚本零依赖（标准库）、只读，可独立运行；`grape_constraint_check.py` 支持 `--changed-files file1,file2` 聚焦 PR 变更。
- **规则 2.0 静态可检项**：`grape_constraint_check.py` 已扩展 A6 表名（grape_t_xxx/grape_admin_t_xxx，存量白名单）、B1 SQL 双模式（sqlite/mysql 单边方言）、D1 i18n（zh/en 语言包 key 一致 + 硬编码中文文案，需 `--changed-files`）；B2 魔鬼数字复用 `magic_number_audit.py`。gate 字段为 `A6`/`B1`/`D1`，输出为候选需复核。
- 脚本不在本仓库时（如审查其他 7 个项目）：从 grape 主仓 `git-repo contents --path {skill_scripts} --ref {sha} --raw` 拉取后本地执行。
- 脚本输出是**候选与问题，不是结论**：每条 finding 需按 Finding 证据契约复核（证据是否成立、是否需人工复核）。

### Step 3 · 逐 Gate + 2.0 规则双轨三态判定（必做）

按 `references/grape-architecture-rules.md` §8.1 适用矩阵选择 Gate（先跑 repo_inventory 确认技术栈）：

|| Gate | 名称 | 适用仓库 | 2.0 规则类别 |
|-----|------|---------|-------------|
| 1 | Grape 核心架构约束 | 所有仓库 | B1（SQL 双模式） |
| 2 | 组织隔离与安全 | grape 主仓必查，其他按需 | C1-C3（可信约束） |
| 3 | 前端规范 | grape-admin 前端、grape-website 必查 | D1-D2（UI 架构约束） |
| 4 | Git 与提交规范 | 所有仓库 | — |
| 5 | 测试规范 | grape / grape-cli / grape-admin / grape-test 必查 | — |
| 6 | 数值证据 | 所有仓库（对照 known-config-values.md） | B2（魔鬼数字，脚本复用） |
| 7 | 架构适配性 | grape 主仓必查，其他按需 | A1-A9（设计架构约束） |

- **双轨判定**：先按 7 Gate（§1-§7）逐项三态，再按 2.0 规则（§10，A1-A9/B1-B2/C1-C3/D1-D2 共 16 条）逐条三态；2.0 规则级别（BLOCKED/Critical/Medium/Informational）见 §10.1。
- 每项三态：**符合 / 不符合（附证据定位 文件+行号/commit sha）/ 不适用（PR 未涉及）**。
- 不符合项按 `templates/finding.md` 契约记录：标题 / Gate（或 2.0 规则 ID）/ 严重度 / 证据（文件+行号+最小代码引用）/ 问题（事实描述）/ 故障场景 / 为什么对 Grape 重要 / 修复 / 验证。
- A3/A4/A5 数值/证据类：走数值证据门禁标签（`verified: code/config/doc` / `measured` / `INSUFFICIENT DATA`），禁止虚假保证。
- 证据不足或需业务判断 → 标注「需人工复核」，不判死。
- 反幻觉自检：每条技术声明前验证——能被仓库代码、项目文档、标准或实测数据支持吗？不能则不作事实陈述；对数值这是绝对的。

### Step 4 · 按 4 级别汇总报告（必做）

按 `templates/pr-review-report.md` 组装：首行（PR 编号、head sha8、模式 A-D、执行位置、重启状态、被中断他人任务数）→ 总体结论（4 级别归类统计 + 合入建议）→ 审查范围 → 逐 Gate 明细表 → 2.0 规则明细 → 发现清单（按级别排序）→ 独立验证（脚本结果摘要）→ 结论与建议。

- 4 级别归类统计：`{N} BLOCKED / {N} Critical / {N} Medium / {N} Informational`。
- 合入建议映射：BLOCKED/Critical 不建议合入；Medium 人工判断（置 pending-review）；Informational 不影响合入。
- 总体结论三态唯一：`APPROVED`（0 BLOCKED / 0 Critical，Medium 全部经人工判断通过或不适用）/ `APPROVED WITH CONDITIONS`（有 Critical 可修复，列出条件）/ `BLOCKED`（有 BLOCKED 或未整改 Critical，给具体技术原因）。
- 敏感值一律掩码（`ghp_****`、`192.168.****`），只留定位。

### Step 4b · Medium 级置 pending-review 人工判断（必做，存在 Medium 级不符合时）

> flow_nodes: pending-review 落地步骤。Medium 级不遵从需人工判断是否合入 PR。

```bash
# 载体按 $GRAPE_PR_TICKET_ID 是否存在分派：PR 无关联 Issue → $PR_NUMBER；真实 Issue → 卡片 id
# 真实 Issue 的 $GRAPE_ISSUE_ID 解析失败时只读回查，勿回落 $PR_NUMBER（会误打 PR 票据）
if [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
  REVIEW_ISSUE_ID="$PR_NUMBER"
else
  REVIEW_ISSUE_ID="${GRAPE_ISSUE_ID:-$(grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | jq -r '.issue_id // .id' 2>/dev/null)}"
fi
PLACED_ISSUE_ID="$(grape issues pending-review --issue_id "$REVIEW_ISSUE_ID" \
  --json '{"review_points":"{N} 项 Medium 级不遵从（{规则 ID 清单}），需人工判断是否合入 PR #{PR_NUMBER}","references":"PR #{PR_NUMBER} + 审查报告评论 id=XXXX"}' --json-out \
  | jq -r '.issue_id // empty')"
```

- 审核点置入后，报告结论标注「Medium 待人工判断」；置点响应返回数字 `issue_id`（`PLACED_ISSUE_ID`，PR-only 亦然）。**`PLACED_ISSUE_ID` 仅作同轮快捷值**——用户回复后的下一轮任务不继承它，续接前须按载体重新解析 id，再传给 `review-pass`/`review-reject`：

```bash
# 续接 id：同轮直接用 PLACED_ISSUE_ID；下一轮按载体解析
if [ -n "${PLACED_ISSUE_ID:-}" ]; then
  CONTINUE_ISSUE_ID="$PLACED_ISSUE_ID"
elif [ -n "${GRAPE_PR_TICKET_ID:-}" ]; then
  CONTINUE_ISSUE_ID="$(grape issues status get --issue_id "$GRAPE_PR_TICKET_ID" --json-out | jq -r '.id // empty')"
else
  CONTINUE_ISSUE_ID="${GRAPE_ISSUE_ID:-$(grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out | jq -r '.issue_id // .id' 2>/dev/null)}"
fi
grape issues review-pass --issue_id "$CONTINUE_ISSUE_ID" --json '{"target":"done/processing","evidence":"..."}' --json-out
# 驳回改用：grape issues review-reject --issue_id "$CONTINUE_ISSUE_ID" --json '{"reason":"..."}' --json-out
```

- `review-pass`/`review-reject` 必带 `--issue_id`（缺参报 `Missing required parameter --issue_id`），且不得传空值（400 `invalid issue_id`）；幂等，`changed:false` 忽略。
- **PR 订阅场景（PR 无关联 Issue）**：该场景**只注入** `$GRAPE_PR_TICKET_ID`（形如 `pr_<pr_num>_<scene>`，API 亦可传 `#pr_` 前缀形式）与 `$PR_NUMBER`，`$GRAPE_ISSUE_ID`/`$ISSUE_NUMBER` 均不注入。置点用 `--issue_id "$PR_NUMBER"`（纯数字，服务端按会话任务归属解析为 PR 票据）；续接 id 由 `grape issues status get --issue_id "$GRAPE_PR_TICKET_ID"` 返回的数字 `id` 解析。不要用空的 `$GRAPE_ISSUE_ID`（400 `invalid issue_id`），不得因 PR 无关联 Issue 跳过本步。服务端返回 404 降级体 `reason=pr_subscription_not_found`（无对应订阅任务、无法唯一映射，`hint` 含替代入口）或 400 `invalid issue_id`（id 为空/畸形）→ **替代入口**：报告仍以 PR 评论承载「待人工判断」结论（`pulls comments create`）并注明限制。
- 无 Medium 级不符合 → 跳过本步。

### Step 5 · 发布 PR 评论（必做）

```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json '{"body":"[QA Agent] PR #'"$PR_NUMBER"' grape架构守护审查报告（head sha: {sha8}｜模式 {X}（{基线描述}）｜执行位置 {worker/build}｜{重启状态}，被中断他人任务 {N} 个）\n\n{报告正文}"}' --json-out
```

- 返回的 comment id 记入 `tasks complete` 的 artifacts。
- 发布失败重试 ≤3 次；仍失败 → Issue 评论说明 + 标注人工介入。

### Step 6 · 收尾 / 交办（必做，任何分支都执行到最后）

1. 输出人类可读摘要：PR 编号、适用 Gate 与 2.0 规则类别、4 级别计数（BLOCKED/Critical/Medium/Informational）、报告评论 id、是否置 pending-review。
2. 需 A2A 交办前，**先做场景节点核验**（必须 A2A 前）：
   ```bash
   echo "scene_id=${GRAPE_SCENE_ID:+set}"
   SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --json-out 2>/dev/null)"
   echo "$SCENE_NODES" | jq -r '[.nodes[]?.tag // .nodes[]?.skill] | unique | join(",")' 2>/dev/null
   ```
   - 命中目标 agent 节点 → 可 A2A；未命中 → **评论说明「当前场景未配置 {agent} 环节」+ 不 A2A**，直接收尾（next_step=reply_comment/done）。
   - **ISSUE_NUMBER 降级（Issue #528）**：`$ISSUE_NUMBER` 为空或非数字（PR 订阅无关联 Issue 场景，此时 `$PR_NUMBER` 为纯数字 PR 号）→ **不调用 A2A 交办**（A2A 的 `issue_number` 必须为数字，占位值会被拒），改为向 PR 评论回帖输出结论/整改建议（`pulls comments create`，报告正文含各项问题与修复建议），`next_step=reply_comment`，由 PR 作者/维护者依据回帖处理。Medium 级审核点不受此降级影响：Step 4b 仍置 pending-review（有真实关联 Issue 用 `$GRAPE_ISSUE_ID`，PR 无关联 Issue 用 `$PR_NUMBER`）。
3. `grape tasks complete`（见 SKILL.md 任务完成流程模板；结构化字段必填）。
   - `APPROVED` 且流程需要 → `a2a handoff --json '{"agent":"sre","payload":{"repository":"...","account":"...","issue_number":N,"pr_number":P,"context":"架构守护审查通过，请继续"}}'`（交办 agent 名 sre）。
   - `BLOCKED` / 需整改 → `a2a handoff --json '{"agent":"coding","payload":{"repository":"...","account":"...","issue_number":N,"pr_number":P,"context":"架构审查发现 N 项问题，请按报告整改"}}'`（交办 agent 名 coding）。
   - ⚠️ Issue #528：`issue_number` 必须为纯数字（`$ISSUE_NUMBER`）；为空/非数字（PR 订阅无关联 Issue）→ 不发起 A2A，走上方「ISSUE_NUMBER 降级」PR 评论回帖路径（Medium 审核点仍按 Step 4b 置位，PR 无关联 Issue 用 `$PR_NUMBER`）。
   - Medium 待人工判断（已置 pending-review）→ 不 A2A，`next_step=reply_comment`，等待用户审阅。
   - 通过且无需交办 → `next_step=done`。
4. 调完即结束任务，不继续等待。

## 错误排查速查

| 现象 | 处理 |
|------|------|
| `No such command 'X'` | 命令名错，核对 `references/grape-cli-reference.md`；仍不确定 `grape commands <关键词>` |
| `pulls get` / API 5xx | `grape tasks wait --task-id` 或 CLI 内置退避重试；仍失败 `grape git ls-remote origin` 核对远端 ref |
| 脚本报错 `not a directory` | `REPO_PATH` 传仓库根目录（含 src/ 或 tests/ 的层级），非子目录 |
| 脚本输出 finding 洪水 | 加 `--min-severity high` 收敛 + `--changed-files` 聚焦 PR 变更文件 |
| 评论发布失败 | 重试 ≤3 次；仍失败 → Issue 评论说明 + 人工介入标注；`pulls comments create` 返回 422 时降级 `git-repo issues comments create --number {PR_NUMBER}`（Issue #585，PR=issue 语义等价） |
| `pulls files` 清单不全 | `--page`/`--per-page` 翻页拉全（Issue #585，默认 per_page=100）；超大 PR 用 `git-repo tree --depth recursive` 兜底 |
| 401 凭据失效 | 说明「凭据已失效」，不换 token |

## 明确禁止

- ❌ 修改文件 / git 写操作 / 合并 PR（纯审查）。
- ❌ 无证据判 BLOCKED；数值无来源仍判通过。
- ❌ 报告复述完整密钥/口令原文（一律掩码，只留定位）。
- ❌ A2A 交办写技能名——交办 **agent**（`coding` / `sre`）。
- ❌ 因「等待」跳过最终收尾（`tasks complete`）——报告发布后即收尾。
