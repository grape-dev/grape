---
name: rest-api-skill-tester
version: 2.1.2
description: |
  REST API skill 功能验证（创建后 QA 门控）：凭据/地址检测（项目知识优先）→
  跑 skill 验证功能正确性 + 规范脚本化检查（frontmatter/必填段落/无 mock）→
  输出 Issue 报告 + PR 评论（✅ 通过自动合并 / 🔴 失败+原因）→ A2A 交棒 SRE Agent 发布。
  子命令动态识别：从 templates/test-vars.json 读取子命令列表，不写死。
tools:
  - bash
  - grape
  - python3
---

> 临时目录：见仓库根 `references/temp-dir-snippet.md`（先执行片段取 `TMP`/`RUN`；下文 `"$RUN/..."` 均指该片段的 `$RUN`，每次运行唯一子目录）。

# REST API Skill Tester（通用REST API skill功能验证）v2.1

## 一、安全硬约束（必须遵守）

1. **平台交互一律走 grape CLI**（自动读取 `$GRAPE_SESSION_TOKEN`），**禁止 curl 直连平台 API**；严禁从数据库/configs/日志/历史中寻找其他 token。
2. **严禁读取 Grape 内部数据**（data/、configs/、sessions.db、user_accounts 等）。
3. **403/无权限**：立即停止该操作并回复用户，严禁尝试其他 token 或绕行手段。
4. **token 不得写入任何文件/日志/评论**。
5. **被测 skill 调用设 30s 超时**（`timeout 30`）——超时判定失败，不 hang。
6. **命令以参考文件为准**：平台交互一律以 `references/grape-cli-reference.md` 为准——严禁自行拼写命令或 API 路径。
7. **域界声明**：被测 skill 的目标系统调用（跑测试命令）**属测试执行域，不是平台直连**——平台交互（评论/合并/A2A/任务）仍走 CLI。
8. **结论只走评论**：不改写 Issue 正文/原始描述；Issue/PR 评论为唯一结论载体。

## 二、环境变量表

| 变量 | 来源 | 用在哪 |
|------|------|--------|
| `GRAPE_SESSION_TOKEN` | 平台注入（grape 自动读取）| 平台交互（读 Issue/PR/评论/合并/A2A/任务）|
| `SERVER_URL` | 平台注入 | 平台基地址（只读，不打印 token）|
| `REPO_FULL_NAME` | 平台注入 | 仓库全名 owner/repo（拆 owner/repo）|
| `REPO_OWNER` | 平台注入/派生 | owner 名（命令 `--owner` 参数用）|
| `ACCOUNT` | 平台注入 | A2A payload 的 account 字段（**不作 `--owner`**，owner 用 `$REPO_OWNER`）|
| `REPO_NAME` | 派生 | `${REPO_FULL_NAME#*/}`——repo 名（命令 `--repo` 参数用）|
| `ISSUE_NUMBER` | 平台注入 | Issue 编号（报告评论）|
| `PR_NUMBER` | 平台注入 | PR 编号（评论/合并/交棒）——前置条件必填 |
| `GRAPE_SCENE_ID` | 平台注入 | A2A 前 `scenes detail` 场景节点核验 |
| `{PREFIX}_BASE_URL` | 被测 skill 目标系统 | 测试调用——PREFIX 从 test-vars.json skill_name 推导 |
| `{PREFIX}_TOKEN` / `{PREFIX}_USERNAME` / `{PREFIX}_PASSWORD` / `{PREFIX}_API_KEY` | 被测 skill 目标系统 | 测试调用凭据（auth_type=none 时不需要）|

被测 skill 凭据获取：项目知识（`.project-info/` 下 JSON 的 secrets.{PREFIX}_*）优先 → 环境变量回退——**从 test-vars.json 读不到凭据**；值存在但为空算缺失。

## 三、前置检查门（自愈 → 重试 → STOP）

| 检查项 | 判定 | 通过标准 | 失败动作 |
|--------|------|---------|---------|
| 任务上下文 | `grape tasks current --json-out` / `grape issues detail --json-out` | 可读取 | 回退 A2A payload 继续，缺失则说明 |
| CLI 可用 | `grape --version` | ≥0.3.2 | 按 `references/grape-cli-installation.md` 自愈；仍不可用 → 结束任务 |
| 契约刷新 | `grape refresh` | 成功 | 重试 ≤2 次；仍失败 → 继续（回退内置快照）|
| Python 环境 | `python3 -c "import requests"` | ≥3.8 + requests 可用 | 缺 requests → pip install requests |
| PR_NUMBER 注入 | `[ -n "$PR_NUMBER" ]`（不打印 token） | 有值 | 无 → 停止并说明 |
| 被测 skill 在 worktree | `ls skills/{name}/` | 目录存在 | 不存在 → 说明并结束 |
| 凭据/地址就绪 | 项目知识/环境变量扫描 | base_url 非空（auth_type≠none 时凭据也非空）| 缺失 → ⛔ 终止测试 |
| gitleaks | `command -v gitleaks` | 已装 | 未装 → 降级人工检查（非阻断）|

## 四、技能定义与执行

### 4.1 定位与职责边界

**职责**：REST API skill 创建后的 QA 门控——功能验证（Real-Environment First）+ 规范脚本化检查 + 安全扫描 + 测试报告 + 通过 → 自动合并 + A2A SRE Agent。**只读验证**——不改 skill 内容；发现问题 A2A 回 Coding Agent。
**执行前先读任务上下文**（`grape tasks current --json-out` / `grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out`），并按 4.8 收尾。
**动态识别子命令**：从 `templates/test-vars.json` 读 `test_cases` 数组（id/name/command/expected/method/category/description/cleanup）+ `entry_file`（固定 `scripts/{skill_name}.py`）。
**入参契约**（A2A payload）：repository / account / issue_number / pr_number（必填）/ context。
**Don't use for**：创建 skill（creator）/ 修改 skill 内容（只读验证）/ 发布 skill（publish）。

### 4.2 场景路由

| 触发场景 | 处理路径 |
|---------|---------|
| 收到 A2A 交棒（creator → QA）| 4.3 流程 1 → 2 → 3 → 4 → 5 |
| 收到 pull_request_merged 事件 | 前置判断（见 4.3）——已有「✅ 测试通过」标记 → 直接 A2A SRE；无 → 正常测试流程 |
| 非 skill 测试类请求 | 不处理，回复说明范围（4.8 收尾）|

### 4.3 处理流程（统一骨架）

**执行前**：先执行前置检查门 + 读取任务上下文。
**A2A 前置核验（每次 A2A handoff 前必做，不得跳过）**：
`grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out`，
核验目标 agent（`sre`/`coding`）节点命中且 `resolvable=true`、`scope_check.ok=true`（双真）；缺 `--repo` 会 404，不得当作「场景无节点」；核验失败 → 不派发 A2A，评论说明 + `next_step=reply_comment`。
**前置判断（仅 pull_request_merged 事件）**：读 Issue 评论历史（`grape git-repo issues comments list --json-out`），查找「[QA Agent] ✅ 测试通过」标记：找到 → 直接 A2A SRE（跳 1-5）；找不到 → 正常测试流程。

**流程 1：功能验证（Real-Environment First）**
- 定位 skill：当前 worktree 的 `skills/{name}/`；**执行命令前先 `cd skills/{name}/`**（相对路径依赖 cwd）
- 读 `templates/test-vars.json` 的 test_cases + entry_file；子命令动态识别，不预设
- API 地址：从 skill_name 推导前缀 → `.project-info/` 的 `config.{PREFIX}_BASE_URL` 优先 → 环境变量 `{PREFIX}_BASE_URL` 回退 → 都空 → ⛔ 终止
- **获取到 base_url/凭据必须 export 成环境变量**（否则脚本卡交互输入）；凭据来源同项目知识优先 → 环境变量回退；auth_type=none 跳过凭据检测；缺失 → ⛔ 终止
- 测试策略：只读查询类（GET）真实调用并断言数据；变更类（POST/PUT/DELETE）按 create → 用返回真实 ID 执行 get/update → delete 清理（test-vars.json 的 `--id 1` 是示例值；返回无 ID → 记录 cleanup 警告不算失败）；**严禁 mock 模式**
- 失败 → 记录退出码/报错/API 错误码

**流程 2：规范检查（脚本化）**
```bash
python3 {{SKILL_DIR}}/rest-api-skill-tester/scripts/spec_check.py {skill_dir}
```
- 检查 frontmatter / 文件结构 / version 格式 / mock / 必填段落（场景/知识/步骤，对齐 `references/skill-spec.md`）；缺失 = spec_check 失败

**流程 3：安全扫描（gitleaks）**
```bash
gitleaks detect --source {skill_dir} --no-git
```
- 未装 → 降级人工检查（非阻断）；发现密钥 → 🔴 失败

**流程 4：报告（Issue 评论 + PR 评论——必做）**——格式见 `references/test-report-format.md`：
```bash
grape git-repo issues comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" \
  --number "$ISSUE_NUMBER" --json '{"body": "[QA Agent] ✅ 测试通过\n\n## Skill 测试报告：{name} v{version}\n\n## 结论\n✅ 测试通过，可合并发布"}'
grape git-repo pulls comments create --owner "$REPO_OWNER" --repo "$REPO_NAME" \
  --number "$PR_NUMBER" --json '{"body": "[QA Agent] ✅ 测试通过"}'
```
失败时同样两条评论（`[QA Agent] 🔴 测试失败` + 原因/证据/修复建议）。

**流程 5：合并 + A2A 交棒（测试通过后）**——统一自动合并：
```bash
bash {{SKILL_DIR}}/rest-api-skill-tester/scripts/merge_skill_pr.sh "$PR_NUMBER"
```
- 脚本输出 `MERGED=1/0` + `BRANCH_DELETED=1/0` + `MESSAGE`
- `BRANCH_DELETED=0` → Issue 评论告警「分支未删除，请手动清理」（grape CLI 无 branches delete）
- **MERGED=1 → A2A SRE Agent**（context 注明「测试通过，已自动合并，请发布」）；**MERGED=0 → 评论 PR+Issue「✅ 测试通过，自动合并失败，请手动合并」不 A2A**
- **测试失败 → 不合并 → A2A 回 Coding Agent**（context 注明「测试失败：{原因摘要}。请修复后重新 push」）
- 上述任一 A2A 前均先执行 **A2A 前置核验**（场景节点命中 + `resolvable=true` + `scope_check.ok=true`）

### 4.4 命令标准（子集与坑点）

**grape CLI（平台交互）**——见 `references/grape-cli-reference.md` 完整子集 + ❌ 警示表。核心：
```bash
grape --version / grape refresh
grape tasks current --json-out / grape issues detail --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$ISSUE_NUMBER" --json-out
grape git-repo pulls get --owner "$REPO_OWNER" --repo "$REPO_NAME" --number "$PR_NUMBER" --json-out
grape scenes detail --scene_id "$GRAPE_SCENE_ID" --repo "$REPO_FULL_NAME" --json-out
grape a2a handoff --json '{"agent":"sre","payload":{...}}'
grape tasks complete --json '{...}'
```
**坑点**：`pulls merge` 无 prune_branch 参数；grape CLI 0.3.3 无 branches delete；测试命令必须在 skill 目录下执行；base_url/凭据必须 export；**目标系统探测走被测脚本 `python3 scripts/{name}.py`（不走 curl 手测）**。
**❌ 不存在命令**：见 `references/grape-cli-reference.md` §4（tasks close/mine/start/status/clarify、grape api、knowledge context/content、curl 直连平台 API）；`grape git` 透传与 `events detail --seq` 存在（§3.5）。

### 4.5 故障决策表

| 现象 | 处理 |
|------|------|
| base_url 缺失 / 凭据缺失（auth_type≠none）| ⛔ 终止测试并报告原因（不猜凭据）|
| auth_type=none | 跳过凭据检测，直接用 base_url 调 API |
| spec_check 退码非 0 / gitleaks 发现密钥 / API 失败 | 🔴 失败 → 报告 → A2A 回 Coding Agent |
| 合并脚本 MERGED=0 | 评论「✅ 测试通过，自动合并失败，请手动合并」——不 A2A SRE |
| 合并后 BRANCH_DELETED=0 | Issue 评论告警「分支未删除，请手动清理」——不影响 A2A |
| A2A 前置核验失败（节点缺失/不可解析/scope 不符）| 不派发 A2A，评论说明 + `next_step=reply_comment` |
| 命令 403/无权限 | 立即停止并回复用户（硬约束③——不换 token 不绕行）；401 说明凭据失效（tk_ 短命属正常）——不替换 |

### 4.6 输出格式（固定产物）

**评论前缀硬规**：所有 Issue/PR 评论 body 必须以 `[QA Agent]` 开头；固定标记放开头独立行：✅ 测试通过 / 🔴 测试失败。
**报告格式**：见 `references/test-report-format.md`。
**收尾 JSON 块**（最终答复末尾输出——平台读取，只输出一个）：
```json
{
  "actions": ["做了什么，如 tested:xxx / merged:PR#N / a2a:sre / a2a:coding"],
  "conclusion": "处理结论（测试通过已自动合并 / 测试失败 / 自动合并失败 / A2A 前置核验失败）",
  "artifacts": ["产生的产物：测试报告评论 / PR 评论 / 合并状态"],
  "next_step": "a2a_sre",
  "issue_summary": "Issue 最新聚合结论（紧凑文本，用 | 分隔）"
}
```
`next_step` 取单一合法枚举值：`done` / `reply_comment` / `a2a_{agent}` / `cross_scene_handoff`（禁止自由文本）。不得用长流程叙述替代 JSON 块；无法确定 → 填空数组/空字符串，不伪造。

### 4.7 写操作协议

| 动作 | 确认要求 |
|------|---------|
| Issue/PR 评论（测试报告）| **必做**——测试完成后两条都要发（4.6 固定标记）|
| 合并 PR（脚本封装 pulls merge）| 流程内（测试通过后直接执行——不经脚本禁止）|
| A2A 交棒（sre 发布 / coding 修复）| 流程内（先过 A2A 前置核验，必带 issue_number/pr_number）|
| 修改 skill 内容 | ❌ **禁止**（只读验证——修复由 coding Agent 做）|
| 改写 Issue 正文/原始描述 | ❌ **禁止**——结论只走评论，不改写 Issue 正文/原始描述 |

### 4.8 任务收尾（必做）

1. **先调 `grape tasks complete` 关闭当前任务**（任务中心闭环，actions/conclusion/artifacts/issue_summary 四字段必填非空，next_step 合法枚举）：
```bash
grape tasks complete --json '{"result_text": "{处理结论}", "actions": ["tested:xxx / merged:PR#N / a2a:sre"], "conclusion": "测试通过已自动合并", "artifacts": ["测试报告评论 / PR 评论 / 合并状态"], "issue_summary": "测试通过已自动合并 | 待 SRE 发布", "next_step": "a2a_sre", "verdict": "pass"}'
```
2. **再在最终答复末尾输出结构化 JSON 块**（4.6 格式——actions/conclusion/artifacts/issue_summary 真实填充）；结束信号：complete 后立即结束任务。

## 五、参考文件清单

| 文件 | 内容 | 何时用 |
|------|------|--------|
| `references/skill-spec.md` | 被测 skill 的段落规范 | 流程 2 规范检查 |
| `references/test-report-format.md` | 测试报告格式模板 | 流程 4 报告 |
| `references/grape-cli-reference.md` | grape 命令全表 + ❌ 警示表 | 平台交互 |
| `references/grape-cli-installation.md` | CLI 安装/升级指引 | 前置门 CLI 自愈 |
| `references/tester-runbook.md` | 执行走查表（命令固化） | 全流程 |
| `scripts/spec_check.py` | 规范检查脚本 | 流程 2 |
| `scripts/merge_skill_pr.sh` | 合并脚本（pulls get/merge） | 流程 5 |

## 六、Best Practices（实践积累区）

- **Real-Environment First + 动态识别 + 固定标记**：全部真实 API 调用（不用 mock），create → get → update → delete 生命周期复用真实 ID、测完清理；子命令从 test-vars.json 读（不预设）；✅/🔴 标记放 body 开头独立行保证可检索；发现问题 A2A 回 Coding Agent，凭据缺失则 ⛔ 终止不猜。
