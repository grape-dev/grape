# Spec: Issue #6406 — 修复 a2a handoff 被 qa_verdict_head_aligned 守卫误拒（transfer mismatch）

> Target branch: `weekly-mys` | Developability: ready | 2026-12-09

## Objective

修正 A2A 派发侧 `qa_verdict_head_aligned` 一致性守卫的对齐判定：调用方已确认
worktree `HEAD` 与远端 PR `head.sha` 指向同一提交时，合规的 `a2a handoff`
（agent=coding）不再以 transfer mismatch 拒绝；拒绝响应给出两枚比对 sha 与显式
`head_sha` 重锚入口，并在「已对齐仍拒绝」分支输出断言日志。

## Scope

### In Scope
- 对齐权威锚点：调用方显式提供的 worktree / 交付 head（`payload.head_sha`、
  `worktree_head_sha`、`delivery_sha` 等）与 `pulls.get(head).sha`
  比对；`adopted tip` / `pushed commit` 仅作诊断日志，不参与判定。
- 显式锚点与远端 head 一致（verdict=pass）→ 放行派发（reason=`head_anchor_aligned_reanchor`）；
  不一致 → fail-open 放行并断言日志（reason=`head_anchor_mismatch_fail_open`），
  不再返回 `qa_verdict_head_aligned`。
- 拒绝响应携带两枚比对 sha（`compared_head_sha` / `compared_live_head_sha`）、
  `head_anchor` 来源、`adopted_tip_sha` / `pushed_commit_sha` 诊断与 `reanchor`
  自愈路径。
- `qa_verdict_head_aligned` 在错误码表（`docs/openapi/12-a2a.md`）登记触发条件与
  自愈入口；请求/响应契约补充新字段。
- 「已对齐仍拒绝」分支输出断言日志（两枚 sha、来源、诊断快照）。
- 测试：已对齐重锚放行、adopted/pushed 漂移不误拒、错误码与自愈路径、断言日志；
  既有 #5034/#5270 用例全绿。

### Out of Scope
- QA pass/fail 判定算法、PR 合入拦截规则、其它守卫错误码族。
- 不改动 `force=true` 语义与 `a2a_qa_verdict_force_bypass` 审计。

## Acceptance Criteria

- [ ] worktree HEAD（显式 head 锚点）与远端 PR head.sha 一致（verdict=pass）时，
      `a2a handoff agent=coding` 成功派发，不返回 `qa_verdict_head_aligned`。
- [ ] rebase/force-push 造成 adopted tip 与 pushed commit 短暂不一致时不误拒合规交办；
      `pushed_commit` 单独传入不驱动对齐判定。
- [ ] verdict=fail 时显式锚点不越过同轮去重：同一 fail verdict 只派发一次且注入最新
      Required 清单。
- [ ] `qa_verdict_head_aligned` 已在错误码表登记，拒绝响应含两枚比对 sha 与自愈路径。
- [ ] 已对齐仍拒绝时输出断言日志。
- [ ] 不回归 #5270 已修的可读 message/error_message；现有测试全通过并新增覆盖用例。

## Risks & Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| 显式锚点被用于绕过已审去重 | Med | 仅在锚点与远端 PR head 一致（或无法证明不一致时 fail-open）放行；默认无锚点仍走原判定 |
| 新增字段影响既有调用方解析 | Low | 只新增可选字段，保留 `skipped`/`reason`/`error_code` 原语义 |
| 误把诊断 sha 当判定源 | Med | `adopted tip`/`pushed commit` 只写日志与响应诊断，不参与对齐判定 |