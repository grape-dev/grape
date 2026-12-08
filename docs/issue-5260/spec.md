# Spec：Issue #5260 — 已关闭 Issue 的 A2A 交办门控放宽与结构化替代指引

> 目标分支：weekly-mys ｜ 来源 Spec 评论 id 205870025 ｜ 开发：coding-cli

## 目标
Issue 因合并 PR 自动关闭后，`POST /api/a2a`（`grape a2a handoff`）不再是死路：
- 口径 A：携带显式后续语义（`payload.context` 后续标记或 `force=true`）时放行派发并产生 A2A 事件；
- 口径 B：未携带时仍拒绝，但返回结构化可执行替代（reopen / 后续语义重试 / force / PR 级交办入口），
  不再是裸 `Error: issue_closed`。
使 coding 修复完成 → QA 复审的链式流水线在 Issue 自动关闭后可闭环，无需人工重开。

## 范围
### In Scope
- `src/domains/runtime/routes/webhook.py`：closed 门禁增加显式后续语义放行分支 + 结构化拒绝响应。
- `src/api/a2a_dispatch_idempotency.py`：后续语义判定/组合判定/替代指引构造，closed 跳过留痕扩展。
- `src/api/a2a_terminal_guard.py`：`_closed_followup` 标记豁免终态守卫二次短路。
- `src/domains/runtime/issues_center.py`：`resume_issue_for_closed_followup` 回流豁免（completed(issue_closed)/pending_review → processing）。
- A2A 协议文档（`docs/openapi/12-a2a.md` / `help/api/12-a2a.md`）、契约（`contracts/a2a_handoff*.schema.json`）与 coding→qa runbook。

### Out of Scope
- #5129（PR 订阅无关联 Issue 时 issue_number 必填）另单处理。
- 不改变 closed 判定来源与既有幂等去重语义（仅门禁在显式后续语义下放行）。

## 验收
- [x] closed Issue + handoff 两条口径均有契约与单测覆盖。
- [x] 口径 A：显式后续语义 / force=true 成功派发并产生事件；无显式语义仍拒绝。
- [x] 口径 B：结构化 JSON（hint/example/error_code/detail.alternatives，含 reopen / PR 级入口）。
- [x] A2A 协议文档 / runbook 增补降级路径。
- [x] 回归：coding→qa 链式场景在 Issue 已自动关闭时可闭环（显式后续语义放行 + 守卫/回流豁免）。
- [x] 现有测试通过 + 新增测试覆盖。
