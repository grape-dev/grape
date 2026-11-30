# Spec: Issue #5108 A2A 交办 context 基准 sha 与交付 sha 对齐

## 目标

A2A 交办（派发）的 payload context 文本基准 sha 与 QA 工位注入的 `GRAPE_DELIVERY_SHA`
口径一致；事件详情同时回显两者及来源、生成时点，下游 QA 不再因锚点不一致多轮空跑。

## 背景

PR #39 在 A2A 排队期间 head 前进两次（477b9aa → 93e2800）。交办 payload 的 context 仍写
「以 477b9aa 为基准」，而交付 sha 已是 93e2800；文本与字段分属两个提交且未标注以何者为准，
QA 按 context 锚点校对，前两轮锚点不一致显式失败、未产出 finding。

## 行为

1. **派发时对齐**：`run_a2a_dispatch`（覆盖正常与排队 drain）在投递前解析当前 PR head 作为
   交付 sha，把 context 中被识别为基准的 sha 重写为该 head；正文其它提交号不动。
2. **权威标注**：PR 查询失败时保留历史 context，payload 写
   `context_sha 仅供参考、以 GRAPE_DELIVERY_SHA 为准`，派发不中断。
3. **双 sha 回显**：事件 payload 落 `context_sha` / `delivery_sha` 及
   `context_sha_source` / `delivery_sha_source` / `context_sha_generated_at` /
   `delivery_sha_resolved_at`；事件详情 `a2a_sha_authority` 结构化回显，历史事件兼容降级为 null。
4. **固定交付锚点**：解析出的 delivery sha 写入任务 env `GRAPE_REVIEW_HEAD_SHA`，建树与
   `GRAPE_DELIVERY_SHA` 注入使用同一提交，消除派发后再次前进的窗口。

## 验收

- [x] 派发后 payload context 基准 sha 与 delivery sha 指向同一提交（排队期间 head 前进场景）。
- [x] 保留历史 context 时 payload/事件详情有「以 delivery sha 为准」权威标注。
- [x] 事件详情回显 context sha 与 delivery sha（含来源与生成/解析时点）。
- [x] 新增「排队期间 PR head 前进（477b9aa → 93e2800）」回归用例。
- [x] 现有测试回归通过。

## 范围外

- #3587（qa-cli 技能侧锚点核对物化与 runbook）
- #3913（A2A 派发基址解析 405）