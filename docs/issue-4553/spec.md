# Spec: Issue #4553 — A2A 幂等窗口在 completed 终态后仍拦截新派发

## Objective

A2A handoff 幂等判定感知前序事件终态：failed/cancelled/superseded 终态后，
同一 issue+scene+agent 的新派发默认放行并返回新 seq；completed 需 force=true
（A14 兼容，保持旧调用方幂等语义）；前序仍在途时继续拦截；未实际
派发的回执用结构化字段（dispatched/reason/existing_seq/existing_status）与成功派发区分。

## Scope

- 在途判定：时间窗去重与 payload fingerprint 仅拦截在途事件（completed 等终态释放）。
- 显式 idempotency_key：终态命中默认重派，派生新轮次键并标记旧事件 superseded。
- 回执：成功派发 dispatched=true；命中/跳过/排队/失败 dispatched=false。
- 契约与文档：`contracts/a2a_handoff_response.schema.json`、`contracts/a2a_handoff.schema.json`、
  `docs/openapi/12-a2a.md`、`help/api/12-a2a.md`。
- 回归测试：completed 放行、running 拦截、显式键 completed 重派、回执字段可区分。

## Acceptance Criteria

- [ ] 前序事件为 completed 时，不带 force 的新 a2a handoff 返回原事件（A14 兼容）；带 force=true 时实际派发并返回新 seq。
- [ ] 前序事件仍 running 时维持幂等拦截，不产生重复派发。
- [ ] 未实际派发时回执带 dispatched=false、reason、existing_seq、existing_status。
- [ ] qa 修复→复审重派、用户新评论追加诉求重派两条闭环无需 force。
- [ ] 相关测试与契约/文档同步通过。