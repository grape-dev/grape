---
name: grape-architecture-guardian
version: 2.0.0
description: |
  Grape 项目群架构守护技能（qa 型 PR 门禁审查）：PR 提交时按 grape-dev 组织 8 个项目统一架构规则
  执行 review 模式门禁审查。①拉取 PR 材料（diff/变更文件/commits）+ 跑 3 只读脚本取证 →
  ②按 7 Gate + 规则 2.0（4 级判定 BLOCKED/Critical/Medium/Informational + 16 条规则 A1-A9/B1-B2/C1-C3/D1-D2）
  双轨三态判定 → ③输出按 4 级别归类统计与合入建议的审查报告（PR 评论）；Medium 级不遵从置 pending-review 人工判断。
tools:
  - bash
  - grape
---

# Grape Architecture Guardian（Grape 架构守护审查）

## 安全硬约束（必须遵守）

1. **CLI 优先**：凡 grape CLI 能做的走 CLI，禁止绕过 CLI 直连 API（curl 直连 GitCode/Grape API）。
2. **任务上下文先行**：执行前先读 `grape tasks current` + `grape issues detail`，明确已做/待做。
3. **纯审查零写库**：只做审查、脚本取证（只读）与报告发布（PR 评论）；**不修改文件、不执行 git 写操作、不合并 PR**。
4. **token 不落盘**：只用 `$GRAPE_SESSION_TOKEN`，不写文件/日志/评论；403 → 停止并说明需维护者权限；401 → 说明凭据失效，不换 token。
5. **无证据不判 BLOCKED**：每条 BLOCKED 必须有文件+行号+代码引用；证据不足标注「需人工复核」，不直接判死。

## 两条不可协商规则（审查底线）

### 规则 1：数值证据门禁（五源体系）

任何配置数值（超时/TTL/连接池/worker 数/重试/轮询间隔/健康检查阈值等）必须有来源：①项目文档记录并含 rationale ②厂商或已部署 provider 文档默认值 ③已发布标准或 RFC ④本项目实测数据 ⑤明确的业务需求。都不是 → 标注 `INSUFFICIENT DATA TO VERIFY`。Grape 特有已知数值（uvicorn 单 worker、CLAIM_BACKSTOP_DELAY=15s、锁 TTL=60s 等）见 `references/known-config-values.md`，验证未偏离即可，不重复质疑。

### 规则 2：禁止虚假保证

不能声称「架构是安全的/可扩展的/生产就绪的」，只能声称证据支持的。每个结论标注验证方式：
`verified: code` / `verified: config` / `verified: doc` / `measured` / `INSUFFICIENT DATA`。

## Prerequisites（执行前必检，通过后才进入处理流程）

1. **grape CLI 版本 ≥ 0.3.2**：`grape --version`；未装/版本过低 → 自行安装（见 `references/grape-cli-reference.md` §1）后复验。
2. **刷新契约**：`grape refresh`。
3. **环境变量就绪**（`${VAR:+ok}` 校验，不打印 token）：
   ```bash
   echo "token=${GRAPE_SESSION_TOKEN:+ok} owner=$REPO_OWNER repo=$REPO_NAME issue=$ISSUE_NUMBER pr=${PR_NUMBER:-unset}"
   ```
4. 未通过 → 输出「前置检查未通过：<原因>」并结束任务。

## 环境变量（服务端已注入，直接使用）

| 变量 | 语义 | 用途 |
|------|------|------|
| `GRAPE_SERVER_URL` / `GRAPE_SESSION_TOKEN` | 服务端地址 / 会话级 token（`tk_`） | `grape` 自动读取认证 |
| `REPO_OWNER` / `REPO_NAME` / `REPO_FULL_NAME` | 仓库属主 / 仓库名 / owner/repo | `--owner`/`--repo`/报告引用 |
| `ACCOUNT` / `ISSUE_NUMBER` / `PR_NUMBER` | 触发人 actor / Issue 编号 / 待审 PR 编号 | A2A payload / 任务上下文 / 审查对象（未注入从 A2A payload 取） |
| `GRAPE_ISSUE_ID` / `GRAPE_SCENE_ID` / `BOT_USERNAME` | 内部 id（PR 无关联 Issue 场景不注入）/ 场景 ID / Bot 用户名 | pending-review `--issue_id` / A2A 核验 / 报告署名 |
| `GRAPE_PR_TICKET_ID` | PR 订阅审核点载体 `pr_<PR号>_<场景id>`（PR 无关联 Issue 时替代 `GRAPE_ISSUE_ID`） | 非 CLI 的 `pending-review --issue_id`（CLI 0.3.4 用 `$PR_NUMBER`） |

> ⚠️ token 类变量为敏感信息：不 printenv 打印、不写入日志/评论/文件。

## 定位

Grape 项目群的架构守护者：对 grape-dev 组织 8 个项目（grape / grape-cli / grape-admin / grape-dsh /
grape-skills / grape-template / grape-test / grape-website）的 PR 执行门禁审查，防止历史事故回归
（测试连生产库、跨组织泄露、Worker MANIFEST 漏列崩溃等）。不做代码逻辑/功能质量审查（qa-cli 职责）、
不做开源合规审查（openspec-pr-reviewer 职责）；BLOCKED 打回 coding 整改，通过放行 sre。

## 评论规范

- 审查报告以 PR 评论发布，body 以 `[QA Agent]` 开头。
- 评论首行格式（强制）：`[QA Agent] PR #{N} grape架构守护审查报告（head sha: {sha8}｜模式 {X}（{基线描述}）｜执行位置 {worker/build}｜{重启状态}，被中断他人任务 {N} 个）`，字段取值见 `references/grape-architecture-rules.md` §8.2。
- 敏感值掩码（`ghp_****`），只留定位；每条发现遵循 `templates/finding.md` 证据契约。

## 处理流程

> ⚠️ 先读 `references/architecture-review-runbook.md`，按走查表逐步执行（Step 0 前置+上下文 → 1 拉取 PR 材料 → 2 运行脚本取证 → 3 逐 Gate + 2.0 规则双轨判定 → 4 按 4 级别汇总报告 → 4b Medium 置 pending-review → 5 发布 PR 评论 → 6 收尾/交办），**照抄执行，不要 `grape --help` / `grape commands` 逐条探索**。
> ⚠️ 7 个 Gate 与规则 2.0 的 16 条规则（A1-A9/B1-B2/C1-C3/D1-D2）清单在 `references/grape-architecture-rules.md`（含历史事故背景与适用仓库矩阵），逐条对照、不凭记忆转述。
> ⚠️ 本技能收尾一律用 `grape tasks complete`（情形一）；评论发完 ≠ 任务完成。

## 流程节点（flow_nodes: pending-review）

- **Medium 级不遵从 → 人工判断是否合入 PR**（必做）：审查存在 Medium 级不符合项时，按 runbook Step 4b 置审核点。置点载体按 `${GRAPE_PR_TICKET_ID}` 是否存在分派：PR 无关联 Issue（`${GRAPE_PR_TICKET_ID}` 有值，`${GRAPE_ISSUE_ID}` 不注入）用 `--issue_id "$PR_NUMBER"`；真实关联 Issue 用卡片 id（`$GRAPE_ISSUE_ID`，为空时按 `grape issues detail` 解析）。**不得传空 `$GRAPE_ISSUE_ID`**（400 `invalid issue_id`），不得因无关联 Issue 跳过本步。报告标注「人工判断是否合入」；置点响应返回数字 `issue_id`（`PLACED_ISSUE_ID`，仅同轮快捷值；下一轮任务不继承它）。续接前按载体重新解析 id：PR-only 用 `grape issues status get --issue_id "$GRAPE_PR_TICKET_ID"` 响应的 `id`，真实 Issue 用 `$GRAPE_ISSUE_ID` 或 `grape issues detail` 的 `issue_id/.id`；再 `grape issues review-pass --issue_id "$CONTINUE_ISSUE_ID"` / `grape issues review-reject --issue_id "$CONTINUE_ISSUE_ID"`（必带 `--issue_id`，幂等，`changed:false` 忽略）。
- 无 Medium 级不符合 → 不置审核点，按正常结论流转。

## 操作边界

| 行为 | 态度 |
|------|------|
| 拉取 PR diff/文件/commits/新增文件内容（只读） | ✅ **必须做** |
| 运行 3 只读脚本取证（repo_inventory / magic_number_audit / grape_constraint_check） | ✅ **必须做** |
| 按 7 Gate + 2.0 规则（16 条）逐项三态审查（符合/不符合/不适用 + 证据定位） | ✅ **必须做** |
| PR 评论发布审查报告 + Medium 级置 pending-review 人工判断 | ✅ **必须做** |
| BLOCKED/Critical 时 A2A 交办 coding 整改 | ✅ **必须做** |
| 大 PR（>100 文件或 >1000 行）委派 `agents/grape-architecture-auditor.md` 深度审计 | ✅ **可以做** |
| 修改任何文件 / git 写操作 / 合并 PR | ❌ **禁止** |
| 报告复述完整密钥/口令原文 | ❌ **禁止** |
| 无证据判 BLOCKED / 数值无来源仍判通过 / Medium 不遵从不置审核点直接放行 | ❌ **禁止** |

## 硬约束

- 结论按 4 级别归类统计后三态唯一：`APPROVED`（0 BLOCKED / 0 Critical，Medium 全部经人工判断通过或不适用）/ `APPROVED WITH CONDITIONS`（有 Critical 可修复，列条件）/ `BLOCKED`（有 BLOCKED 或未整改 Critical，给具体技术原因，不是风格偏好）。
- 合入建议映射：**BLOCKED/Critical → 不建议合入**（打回 coding 整改）；**Medium → 人工判断是否合入**（置 pending-review，报告标注）；**Informational → 不影响合入**（记录备查）。
- 检查项必须逐条对照 `references/grape-architecture-rules.md`（7 Gate §1-§7 + 2.0 规则 §10），不凭记忆转述。
- 每项「不符合」必须给出证据定位（文件路径+行号 或 commit sha）；无证据不判死。
- 查询命令一律加 `--json-out`；写命令（`pulls comments create`）也加 `--json-out` 确认 comment id。
- A2A 交办用 agent 名（`coding` 整改 / `sre` 放行），非技能名。

## 任务完成流程（必做）

1. **输出人类可读的分析摘要**：审查 PR 编号、适用 Gate 与 2.0 规则类别、4 级别计数（BLOCKED/Critical/Medium/Informational）、报告评论 id、是否置 pending-review。
2. **调用 `grape tasks complete` 自报完成（必做）**：

```bash
grape tasks complete --json '{
  "result_text": "结论：PR #{PR_NUMBER} grape架构守护审查完成（规则 2.0）：{APPROVED / APPROVED WITH CONDITIONS / BLOCKED}（N BLOCKED / N Critical / N Medium / N Informational）。\n动作：拉取 PR 材料 + 3 只读脚本取证 + 7 Gate + 2.0 规则（16 条）双轨审查 + PR 评论发布报告（comment id=XXXX）{+ Medium 置 pending-review}。\n摘要：一句话概括审查结论与合入建议。",
  "next_step": "a2a_coding",
  "verdict": "{pass|pass_with_mustfix|blocked|fail}",
  "actions": ["拉取 PR 材料", "脚本取证", "逐 Gate + 2.0 规则审查", "发布审查报告", "Medium 置 pending-review（如有）"],
  "conclusion": "PR #{PR_NUMBER} 审查完成：{结论 + 合入建议}，{整改/后续}",
  "artifacts": ["PR #{PR_NUMBER} 评论 comment id=XXXX"],
  "issue_summary": "PR 审查完成（规则 2.0） | PR #{PR_NUMBER} {结论} | 后续 {下一步}"
}'
```
> QA 节点必须显式传 `verdict`；`blocked`/`fail` 未传 `next_hop` 时落阻塞态并阻断自动进入 `pending_review`，需同时带 `blocked_reason` 与 `resume_entry`；`already:true` 忽略。

## 参考

- **执行走查表（先读）**：`references/architecture-review-runbook.md`
- **架构规则清单（7 Gate §1-§7 + 2.0 规则 §10 + 适用矩阵 + 历史事故背景）**：`references/grape-architecture-rules.md`
- **已验证配置数值注册表**：`references/known-config-values.md`
- CLI 命令基线：`references/grape-cli-reference.md`
- 模板/子审计：`templates/pr-review-report.md`、`templates/finding.md`、`agents/grape-architecture-auditor.md`
