# QA-MattPocock 执行走查表（runbook）

> 目的：把「两轴审查 → 分轴报告 → 分流」的**步骤 + 确切命令**固化，Agent **照着执行、不要查 `--help`**。
> 环境变量：`$REPO_OWNER`/`$REPO_NAME`/`$ISSUE_NUMBER`/`$PR_NUMBER`/`$REPO_FULL_NAME`/`$GRAPE_WORK_BRANCH`。owner 只用 `$REPO_OWNER`。
> 评论前缀硬规：`[QA Agent]`。
> 防抖纪律：一条命令取到即继续；命令失败先看完整错误；owner 不硬猜。

---

## 统一流程

### Step 0 · 前置 + 上下文（必须最先）
```bash
grape --version; grape refresh
grape tasks current --json-out
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
grape git-repo pulls files --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
grape git-repo pulls comments list --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
```

### Step 1 · 固定审查点 + 找 Spec + 收集 standards 源（必做）
```bash
# 固定点：HEAD..merge-base（三分点）与提交列表
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out   # base/head
# Spec 来源：commit 关联 Issue/Spec 文件（GitCode 本地用 issues detail 找）
grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path GLOSSARY.md --raw 2>/dev/null  # 领域词汇
grape git-repo contents --owner "$REPO_OWNER" --repo "$REPO_NAME" --path {CODING_STANDARDS|CONTRIBUTING}.md --raw 2>/dev/null
```
- 找 Spec：Issue 评论（mattpocock Spec）/ Spec 文件；找不到 → 问用户；无 Spec → Spec 轴跳过并注明。
- standards：repo 文档 + 异味基线（见 `two-axis-review-guide.md`）。
- **契约面判定**：用 `pulls files` 与 diff 判断是否触及 plugin.json / manifest.json、CLI 子命令表、OpenAPI 或 JSON Schema、MCP 工具声明、SKILL.md frontmatter、版本号，或 Issue 带契约类标签 → 记 `contract_gate=triggered` 并列出命中文件/面；否则记 `contract_gate=skipped` 并写明「未涉及契约面」。触发判据与六面表见 `two-axis-review-guide.md` §契约六面门。

### Step 2 · 两轴并行子代理审查（必做）
同时发起两个子代理（Standards / Spec），互不共享上下文，聚合报告：

- **Standards 子代理**：diff + standards 文件 + 异味基线（全文）；报告（a）违反文档规范（引用 文件+规则）、（b）基线异味（命名 + 引用 hunk）；区分硬违规 vs 判断项；工具已强制的跳过；<400 词。**`contract_gate=triggered` 时**，按 `two-axis-review-guide.md` §契约六面门逐面出结论（六行齐全、每行带证据；未观察标 `unobserved`；规则编号只引用 `plugin-tester/references/tester-checklist.md` 与 `plugin-publish` 发布四步，不复制正文）；未触发 → 写「未涉及契约面」。
- **Spec 子代理**：diff + Spec 全文；报告（a）Spec 要求但缺失/部分（引 Spec 行）、（b）diff 中未要求的（scope creep）、（c）实现可疑；<400 词。
- 本地执行：用 `grape git diff`/读取仓库文件喂给子代理；或按工具能力开并行子进程（agent 自实现表单代理）。

### Step 3 · 聚合分轴报告（必做）
发布 PR/Issue 评论（body 以 `[QA Agent]` 开头）：
```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json '{"body":"[QA Agent] 两轴审查报告\n\n## Standards\n{分轴结果}\n\n### Contract（契约六面）\n{契约面逐面结论 + 证据；未触发写「未涉及契约面」}\n\n## Spec\n{分轴结果}\n\n{汇总 + merge-danger 门}"}' --json-out
```
- 两轴分别 `## Standards` / `## Spec`，**不合并排名**；末尾单行各轴 total + 该轴最差项 + **merge-danger 门**（door 单向/双向 + blast radius）。
- `contract_gate=triggered` 时，`### Contract（契约六面）` 六行逐面给 pass/fail/unobserved + 证据；未观察项不得判通过；任一面失败按契约缺陷计入 Standards 并进入 Step 4 打回。

### Step 4 · 分流（必做）
- **发现需修** → A2A coding-mattpocock（agent 名 coding，带两轴清单）：
```bash
# A2A 前场景节点核验（J3a 命中 + J3b resolvable=true / scope_check.ok=true，任一不满足不派发）
SCENE_NODES="$(grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out 2>/dev/null)"
if [ -z "$SCENE_NODES" ]; then
  echo "BLOCK: 场景核验失败（未绑定/取数失败，不当作无节点）→ 不 A2A，评论说明 + next_step=reply_comment"
elif echo "$SCENE_NODES" | jq -e --arg a "coding" 'any(.nodes[]?; ((((.tag // "")|ascii_downcase) == $a) or (((.skill // "")|ascii_downcase) == $a)) and ((.resolvable // false) == true) and ((.scope_check.ok // false) == true))' >/dev/null 2>&1; then
  echo "OK: 场景含命中且 resolvable=true、scope_check.ok=true 的 coding 节点 → 可 A2A"
else
  echo "BLOCK: 场景不含可解析且 scope 校验通过的 coding 节点（未命中 / resolvable 或 scope_check 非真）→ 不 A2A，评论说明 + next_step=reply_comment"
fi
# 核验通过才发起 A2A
grape a2a handoff --json '{
  "agent": "coding",
  "payload": {
    "repository": "'"$REPO_FULL_NAME"'",
    "account": "'"$ACCOUNT"'",
    "issue_number": '"$ISSUE_NUMBER"',
    "pr_number": '"$PR_NUMBER"',
    "context": "两轴审查发现：{Standards {n} 项 + Spec {m} 项清单}。请修复并更新 PR，随后回 QA 复审。"
  }
}' --json-out
```
- 场景节点核验失败或未命中 → 评论说明，不 A2A，`next_step=reply_comment`。
- 契约面失败或 `unobserved` 不得判过门：A2A context 必须列出失败/未观察的面与所需证据（字段/校验/子命令/MCP/插件链路/市场一致性）。
- **通过** → 评论「合入提示」（本场景无 sre，合入/部署交人工）：
```bash
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" \
  --json '{"body":"[QA Agent] 两轴审查通过（Standards 0 / Spec 0）。merge-danger: {door}/{blast}。可人工合入。"}' --json-out
```

### Step 5 · 任务完成流程（必做）
按 SKILL「任务完成流程」调用 `grape tasks complete`（next_step=`a2a_coding` 或 `reply_comment`，`verdict` 必须显式为 `pass` / `pass_with_mustfix` / `blocked` / `fail`；阻塞/未通过未传 `next_hop` 时需带 `blocked_reason` 与 `resume_entry`）。`already:true` 忽略，结束任务。

---

## 错误排查速查

| 现象 | 处理 |
|------|------|
| `No such command 'X'` | 命令名错，核对 runbook/reference；仍不确定 `grape commands {关键词}` |
| `unknown request field(s): ...` | `--json` 字段越界，看 `grape {g} {v} --help` Body fields 删多余 |
| PR 评论 405（已合并） | 改发 Issue 评论 |
| 401/403 | 说明凭据失效/需 `grape_`，不换 token |
| 找不到 Spec | 先问用户；无 Spec 则 Spec 轴跳过并注明 |

## 明确禁止

- ❌ 合并双轴排名 / 挑跨轴 winner。
- ❌ 直接合入 PR / 修改代码 / 删除 PR。
- ❌ 虚构证据 / 未观察标"已确认"。
- ❌ 无 Spec 却臆断 Spec pass。
- ❌ 裸 `git`（一律 `grape git`）。
- ❌ 不因"等待"跳过 Step 收尾（tasks complete）。