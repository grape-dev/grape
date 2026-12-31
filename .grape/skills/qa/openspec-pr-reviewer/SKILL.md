---
name: openspec-pr-reviewer
version: 1.4.1
description: |
  qa 型 PR 双轨审查技能（增量口径）：①开源合规审查——基于《开源项目正式开源前通用优化方案》§0-§7 对本 PR 增量逐条三态对照；②代码坏味道审查——基于八大类 Code Smells 清单静态识别可维护性/性能/并发风险。
  ①拉取 PR diff/变更文件/PR 范围 commit（base..head）/新增文件 → ②按 §0-§7 + 八大类坏味道逐项三态审查 →
  ③本轮结论仅由本 PR 引入问题决定；存量问题（合规/坏味道）列入「遗留项跟踪」区（不判不符合、不影响结论、每轮仅更新状态）→
  ④PR 评论输出同一份报告：合规结论与坏味道结论并列、互不改变对方判据。
tools:
  - bash
---

# openspec-pr-reviewer（PR 开源合规审查）

## 安全硬约束（必须遵守）

1. **CLI 优先**：凡 grape CLI 能做的走 CLI，禁止绕过 CLI 直连 API（curl 直连 GitCode/Grape API）。
2. **任务上下文先行**：执行前先读 `grape tasks current` + `grape issues detail`，明确已做/待做。
3. **纯审查零写库**：只做审查与报告发布（PR 评论）；**不修改文件、不执行 git 写操作、不合并 PR、不回改 PR 分支**。
4. **token 不落盘**：凭据只经 `$GRAPE_SESSION_TOKEN`（直连）或 `$GRAPE_AUTH_FILE`（worker 0600 文件，`grape` 自动读取）到达；技能自身不读、不写、不打印凭据值。403 → 停止并说明需维护者权限；401 → 说明凭据失效，不换 token。
5. **报告不泄密**：报告中的证据引用对敏感值做掩码（如 `ghp_****`），只给定位（文件+行号/commit sha），不复述完整密钥原文。

## Prerequisites（执行前必检，通过后才进入处理流程）

1. **grape CLI 版本 ≥ 0.3.2**：
   ```bash
   grape --version
   ```
   未装/版本过低 → 自行安装（见 `references/grape-cli-reference.md` §1）后复验。
2. **刷新契约**：
   ```bash
   grape refresh
   ```
3. **环境变量就绪**（`${VAR:+ok}` 校验，不打印 token）：
   ```bash
   echo "auth=${GRAPE_AUTH_READY:-no} token=${GRAPE_SESSION_TOKEN:+ok} authfile=${GRAPE_AUTH_FILE:+ok} owner=$REPO_OWNER repo=$REPO_NAME issue=$ISSUE_NUMBER pr=${PR_NUMBER:-unset}"
   ```
4. 判据：`GRAPE_AUTH_READY=1`，或 `GRAPE_SESSION_TOKEN` 非空，或 `GRAPE_AUTH_FILE` 指向存在的文件
   —— 任一成立即视为凭据已注入（worker 模式 token 被 dsh scrub，只有 auth-file 通道）。
   三者皆无 → 输出「前置检查未通过：未检测到凭据通道」并结束任务。

## 环境变量（服务端已注入，直接使用）

| 变量 | 语义 | 用途 |
|------|------|------|
| `GRAPE_SERVER_URL` / `GRAPE_SESSION_TOKEN` / `GRAPE_AUTH_FILE` / `GRAPE_AUTH_READY` | 服务端地址；会话凭据的两种到达方式（env token / 0600 文件）与服务端发布的就绪标记 | 认证与前置检查（`grape` 自动读取凭据） |
| `REPO_OWNER` / `REPO_NAME` / `REPO_FULL_NAME` | 仓库属主 / 仓库名 / owner/repo | `--owner` / `--repo` / 报告引用 |
| `ACCOUNT` | 触发人 actor | A2A payload `account` |
| `ISSUE_NUMBER` | Issue 编号 | 任务上下文 |
| `PR_NUMBER` | 待审 PR 编号 | 审查对象（未注入时从 A2A payload 取） |
| `GRAPE_ISSUE_ID` / `GRAPE_SCENE_ID` | 需求卡片内部 id / 当前场景 ID | `--issue_id` / A2A 前 scenes detail 核验 |
| `BOT_USERNAME` | Bot 平台用户名 | 报告署名 |

> ⚠️ token 类变量为敏感信息：不 printenv 打印、不写入日志/评论/文件。

## 定位

PR 双轨审查员：①**开源合规**——按《开源项目正式开源前通用优化方案》§0-§7 逐条对照，输出三态结论 + 证据定位 + 整改建议；②**代码坏味道**——按八大类 Code Smells 清单静态识别本 PR 引入代码的可维护性/性能/并发风险。两轨结论并列、互不改变对方判据。不做功能/逻辑正确性判定，不做修复（整改由 coding 节点执行，修完重新提交审查）。

## 能力项（双轨）

| 轨道 | 依据清单 | 输出 |
|------|---------|------|
| 开源合规（原有） | `references/openspec-checklist.md` §0-§7 | 通过/不通过 + 逐项三态 + 整改建议 |
| 代码坏味道（v1.3.0 新增） | `references/code-smells-checklist.md` §CS1-§CS8 | N 项发现（🔴Critical/🟡Required/🔵Suggestion）+ 证据定位 + 危害 + 修复建议 |

- 坏味道八大类：①经典 22 种 Fowler 坏味道 ②命名/注释/格式 ③错误处理反模式 ④性能反模式 ⑤设计/架构反模式 ⑥各语言特有坑 ⑦并发/异步反模式 ⑧工程协作反模式（不与合规 §2 commit 检查重复）。
- 严重度：🔴Critical（线上事故/数据错误/不可恢复故障）、🟡Required（明显维护性/性能损耗）、🔵Suggestion（风格与整洁）；证据不足 → 需人工复核，不判死。

## 评论规范

- PR 审查报告一律 `git-repo pulls comments create` 发布（带 `--json-out` 回读 comment id），body 以 `[QA Agent]` 开头。
- 报告含：总体结论（通过/不通过/需人工复核项）/ 逐项明细表（章节·检查项·三态·证据定位）/ **代码坏味道报告**（独立区块）/ 整改建议清单。
- 两条结论并列呈现（合规结论 + `坏味道审查：N 项发现（X Critical/Y Required/Z Suggestion）`），不合并不推导。
- 敏感值掩码，只留定位；存疑项标「需人工复核」，不直接判死。

## 处理流程

> ⚠️ 先读 `references/openspec-review-runbook.md`，按走查表逐步执行（Step 0 上下文 → 1 拉取 PR 材料 → 2 合规逐章 + 坏味道逐类审查 → 3 汇总报告 → 4 发布 PR 评论 → 5b Agent feedback 审视 → 5 收尾），**照抄执行，不要 `grape --help` / `grape commands` 逐条探索**。
> ⚠️ 审查依据：合规 = `references/openspec-checklist.md`（§0-§7，含 §1.1 敏感信息全清单）；坏味道 = `references/code-smells-checklist.md`（§CS1-§CS8 八大类，条目三态可勾选）。
> ⚠️ 本技能收尾一律用 `grape tasks complete`（情形一）；评论发完 ≠ 任务完成。

## 操作边界

| 行为 | 态度 |
|------|------|
| 拉取 PR diff/文件/commits/新增文件内容（只读） | ✅ **必须做** |
| 按 `openspec-checklist.md` 逐项三态审查 | ✅ **必须做** |
| 按 `code-smells-checklist.md` 逐类坏味道审查（静态可维护性/性能/并发） | ✅ **必须做** |
| PR 评论发布审查报告（证据定位+整改建议+独立坏味道区块） | ✅ **必须做** |
| 存疑项标注「需人工复核」 | ✅ **必须做** |
| 大 PR 分批拉取 diff、聚焦新增/修改与 commit message | ✅ **可以做** |
| 修改任何文件 / git 写操作 / 合并 PR | ❌ **禁止** |
| 报告复述完整密钥/口令原文 | ❌ **禁止** |
| 功能/逻辑正确性判定（业务是否实现正确、运行验证结论） | ❌ **禁止** |

## 硬约束

- **增量口径（最高优先）**：审查对象 = 本 PR 引入的内容（diff + PR 范围内 commit + 新增文件）。两条轨道结论均仅由增量结果决定；分支历史存量问题（历史中文 commit、历史 author、既有内部文档、既有坏味道）只进报告「遗留项跟踪」区，不判不符合/不判发现、不影响结论；前轮遗留项仅更新状态，不重复指认。
- **两轨互不影响**：坏味道结论不改变开源合规总体结论的判据，反之亦然；报告分区并列呈现，不合并不推导。
- 审查项必须逐条对照 `references/openspec-checklist.md`，不凭记忆转述规范。
- 坏味道必须逐条对照 `references/code-smells-checklist.md` §CS1-§CS8，每条发现给出「类别/坏味道名/严重度/证据定位/危害/修复建议」。
- 每项「不符合」与每条坏味道发现必须给出证据定位（文件路径+行号 或 commit sha），无证据不判死。
- 敏感信息检查必须覆盖 checklist §1.1 全部类型（云厂商密钥/PAT/数据库口令/SSH口令/内网网段与域名/内部账号/私有依赖）。
- commit message 检查：英文 + Conventional Commits 格式 + `(Closes #N)`/`(Issue #N)` 后缀保留（仅限本 PR 新增 commit）。
- 查询命令一律加 `--json-out`。
- A2A 交办用 agent 名（如 `coding` 整改 / `sre` 发布），非技能名。

## 任务完成流程（必做）

1. **输出人类可读的分析摘要**：审查 PR 编号、合规检查项总数与符合/不符合/不适用计数、**坏味道发现计数（X Critical/Y Required/Z Suggestion）**、报告评论 id。
2. **Agent feedback 审视（必做环节；提交可选）**：tasks complete 之前审视一次是否遇 CLI/技能体验问题、有无明确可执行建议；**仅在有明确建议时**调用 `grape feedback submit` 上报（无建议不调用，每任务 ≤2 条、429 即停、失败静默不影响主流程；description 含 source_agent/skill/location/repro/expected/actual 溯源要素，命令样例见 runbook Step 5b）。审视结论写入 `actions`。
3. **调用 `grape tasks complete` 自报完成（必做）**：

```bash
grape tasks complete --json '{
  "result_text": "结论：PR #{PR_NUMBER} 双轨审查完成——①开源合规：{通过/不通过（N 项不符合，M 项需人工复核）}；②坏味道：{K 项发现（X Critical/Y Required/Z Suggestion），W 项需人工复核}。\n\n动作：\n• 拉取 PR 材料（diff/文件/commits）\n• 按规范 §0-§7 逐项合规审查\n• 按 code-smells-checklist §CS1-§CS8 逐类坏味道审查\n• PR 评论发布报告（comment id=XXXX）\n\n产出：\n- PR #{PR_NUMBER} 审查报告评论（合规+坏味道双区块）\n\n摘要：一句话概括双轨结论。",
  "next_step": "a2a_coding",
  "verdict": "{pass|pass_with_mustfix|blocked|fail}",
  "actions": ["拉取 PR 材料", "合规逐章审查", "坏味道逐类审查", "发布 PR 审查报告", "Agent feedback 审视：{无建议 / 已提交 #xxx}"],
  "conclusion": "PR #{PR_NUMBER} 双轨审查完成：①合规 {结论}；②坏味道审查：{K} 项发现（{X} Critical/{Y} Required/{Z} Suggestion）；{整改/后续}",
  "artifacts": ["PR #{PR_NUMBER} 评论 comment id=XXXX"],
  "issue_summary": "PR 双轨审查完成 | PR #{PR_NUMBER} 合规 {结论} | 坏味道 {K} 项发现 | 后续 {下一步}"
}'
```

> ✅ QA 节点必须显式传 `verdict`；`blocked`/`fail` 未传 `next_hop` 时落阻塞态并阻断自动进入 `pending_review`，需同时带 `blocked_reason` 与 `resume_entry`；`already:true` 忽略。

## 参考

- **执行走查表（先读）**：`references/openspec-review-runbook.md`
- **开源合规检查项清单（规范 §0-§7 展开）**：`references/openspec-checklist.md`
- **代码坏味道检查项清单（八大类 §CS1-§CS8）**：`references/code-smells-checklist.md`
- CLI 命令基线：`references/grape-cli-reference.md`
