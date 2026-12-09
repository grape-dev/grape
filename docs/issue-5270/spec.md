# Spec: Issue #5270 — qa_verdict 门禁对纯工序交办误拒且无诊断信息

> Target branch: `weekly-mys` | Developability: ready | 2026-12-01

## Objective

修正 A2A handoff 的 `qa_verdict` coding 派发守卫：当 QA 已通过、verdict head 与 PR
live head 一致，但本次交办只是 rebase/squash 等**不改代码**的工序类操作时，不再以
裸错误码 `qa_verdict_head_aligned` 直接拒绝；同时把拒绝响应升级为可诊断的结构化错误，
并为 `force=true` 放行写入专属审计留痕。

复现证据：`grape 0.3.4`、`source_agent=qa`、`skill=device-lifecycle-qa 1.8.0`、
后端 a2a_event seq 153153 / 153159 / 153162，seq 153153 自述「rebase+squash 完成，
未引入任何代码改动」。

## Scope

### In Scope
- 区分「QA pass 后的代码修复派发」与「仅 rebase/squash 等不改代码工序」，后者放行。
- 拒绝时返回结构化错误：`verdict_head` / `pr_live_head` / `aligned` / `criterion` /
  `force`（switch、placement、usage、boundary、audit）/ `procedure_hint`。
- `force=true` 越过本门禁时写审计：通用 `a2a_force_handoff` + 专属
  `a2a_qa_verdict_force_bypass`。
- runbook（`docs/openapi/12-a2a.md`）补充触发条件、误报场景、force 边界。
- 新增测试：纯工序放行、拒绝错误可读性、force 审计。

### Out of Scope
- 不重写 A2A 交办协议；不改动 QA pass/fail 判定算法。
- 不改变 `head_mismatch` / 无 verdict 等既有 fail-open 行为。

## Acceptance Criteria

- [ ] 纯 rebase/squash（不改代码）在 QA pass 且 head 一致时正常交办，
      命中 `qa_verdict_procedure_dispatch`，不再被 `qa_verdict_head_aligned` 拒绝。
- [ ] 拒绝响应含 head 对比、aligned、判据说明与 force 开关及边界（替换裸错误码）。
- [ ] 仅出现 rebase/修复冲突等真实代码修复的 context **不会**被误判为纯工序。
- [ ] `force=true` 放行时产生 `a2a_qa_verdict_force_bypass` 审计留痕。
- [ ] runbook 补充触发条件、误报场景与 force 使用边界。
- [ ] 现有测试通过；新增三组覆盖测试。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| 工序判据过宽 → 绕过真实代码修复去重 | High | 文本兜底要求「工序语义 + 无代码改动语义」同时成立；显式字段优先；保留 head 一致前提 |
| 结构化字段影响既有调用方解析 | Med | 保留 `skipped` / `reason` / `error_code` 原语义，仅新增字段 |
| force 被滥用 | Med | 专属审计留痕 + runbook 明确边界 |

## Open Questions
- 无。