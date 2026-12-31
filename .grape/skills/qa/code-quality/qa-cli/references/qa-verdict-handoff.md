# qa_verdict_inconclusive 门禁与轻量交棒路径（Step 5 / Step 7 细化）

> 本文件承载 `qa_verdict_inconclusive` 门禁前置条件、需修改场景的两条交棒路径与 `tasks complete` 的 `verdict` / `next_hop` 字段口径；执行走查主流程见 `qa-runbook.md` Step 5 / Step 7。

## 1. 门禁真实前置条件（实测）

门禁要求**当前 qa 事件**已产出结构化 verdict：`grape issues qa-conclusion` 登记成功，或该事件已以 `tasks complete` 的 `verdict` 落定。

当前 qa 事件仍 running / 尚无结构化 verdict 时，`grape a2a handoff` 返回 rc=1 `Error: a2a handoff failed: qa_verdict_inconclusive`。**重试同参、换 agent、换幂等键均无效**（禁止重复派发），按下方路径 B 补救。

## 2. 需修改场景的两条交棒路径（单轮择一，禁双发）

| 路径 | 适用分支 | 动作 | 成功判据 / 留痕 |
|---|---|---|---|
| A · 直接 `a2a handoff` | 门禁已满足（当前 qa 事件 verdict 已登记 / 已落定） | `grape issues qa-conclusion` 登记 → `grape a2a handoff` | `exit=0` 且 `a2a status` / `events[].seq` 取到事件 seq（Step 5 编号核验） |
| B · `tasks complete` 轻量交棒 | 门禁未满足（A 被 `qa_verdict_inconclusive` 拦截） | **不重试 A**：Step 6 照常发结论评论 → Step 7 `grape tasks complete --json` 显式传 `"verdict":"fail"` 与 `"next_hop":"coding"` | 回执返回 `next_hop.seq`（取不到时用 `grape a2a status --repository "{REPO_FULL_NAME}" --issue_number "{ISSUE_NUMBER}" --json-out` 回读 `events[].seq` 核验） |

- **先后关系**：先试 A；A 被门禁拦截即转 B（同轮**只交办一次**，B 之后不再补发 A）；B 的 `next_hop` 取值固定 `coding`，`verdict` 固定 `fail`（与需修改结论一致）。两条路径交办前均按 `qa-runbook.md` Step 5 校验场景 nodes 含 `resolvable=true` 且 `scope_check.ok=true` 的 coding 节点。
- **不适用 B 的分支**：审查通过（交办 sre 用 `verdict=pass`）、折叠轮、仅回执轮——均不传 `next_hop`，按原路径收尾。

```bash
# 路径 B 最小样例（Step 5 的 a2a handoff 被 qa_verdict_inconclusive 拦截时；完整模板与回读见第 3 节）
grape tasks complete --json '{
  "result_text": "PR #{PR_NUMBER} 审查结论：需修改；已轻量交棒 coding（next_hop.seq={seq}）",
  "next_step": "a2a_coding",
  "verdict": "fail",
  "next_hop": "coding"
}' --json-out
```

## 3. Step 7 `verdict` / `next_hop` 字段口径

- `verdict` 按审查结论传 `pass` / `pass_with_mustfix` / `fail` / `blocked` / `infra_error` / `policy_blocked`；`blocked`/`fail` 且未传 `next_hop` 时落阻塞态并阻断自动进入 `pending_review`，同时传 `blocked_reason` 与 `resume_entry`。
- `next_hop` **只在需修改分支且 Step 5 路径 A 被 `qa_verdict_inconclusive` 拦截时**传 `coding`（其它分支不传该字段）。
- 传 `next_hop` 时平台按请求体执行轻量交棒，回执（`--json-out`）返回 `next_hop.seq`；取不到则按第 2 节同口径用 `grape a2a status --repository "{REPO_FULL_NAME}" --issue_number "{ISSUE_NUMBER}" --json-out` 回读 `events[].seq` 核验。
- `next_hop.seq` 记入 `artifacts` 作交办证据；同轮**不得**再补发 Step 5 的 `a2a handoff`（单轮只交办一次）。

```bash
# 路径 B 样例：审查结论 = 需修改，且 Step 5 直接 a2a handoff 已被 qa_verdict_inconclusive 拦截
grape tasks complete --json '{
  "result_text": "结论：PR #{PR_NUMBER} 审查完成，需修改（发现 X 项问题）。回执落点：location=pr#{PR_NUMBER}（issue_comment 触发轮写 location=issue#{ISSUE_NUMBER}）comment_id={comment_id}。轻量交棒：next_hop.seq={seq}",
  "next_step": "a2a_coding",
  "verdict": "fail",
  "next_hop": "coding",
  "actions": ["代码审查 + 工作流审查", "发布问题评论 + 汇总评论", "任务完成轻量交棒 coding（A 路径被 qa_verdict_inconclusive 拦截）", "A0b 折叠：无", "Agent feedback 审视：{无建议 / 已提交 #xxx}"],
  "conclusion": "PR #{PR_NUMBER} 审查结论：需修改；发现问题 {n} 项；已轻量交棒 coding",
  "artifacts": ["审查报告回执（location=pr#{PR_NUMBER}，comment id=XXXXXX）", "轻量交棒 next_hop.seq=XXXX"],
  "issue_summary": "PR #{PR_NUMBER} 审查完成 | 结论 需修改 | 发现 {n} 项 | 已轻量交棒 coding"
}'
```