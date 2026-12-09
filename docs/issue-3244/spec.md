# Spec: Issue #3244 — 过期接管会话上调 finish 返回假成功

> 开发基线：weekly-mys

## 目标

修复 `POST /api/takeover/sessions/{id}/finish` 对 `expired` 会话返回 `{ok:true}` 零动作假成功的缺陷。

## 背景

`finish_takeover` 的幂等分支（`status != active`）统一返回 `{ok:true, changed:false}`。
当会话已被平台/租约 sweeper 置为 `expired`（或用户已 `abort`）时，该分支不做任何动作，
却向客户端报告成功，导致 grape-kit 误渲染“交回完成、流水线已从断点继续”。

## 范围

### In Scope
- 幂等分支按会话状态细分：仅 `finished` 维持幂等成功语义（含 handoff 补派发）。
- `expired` → HTTP 409 + 结构化错误体（`ok:false`、稳定 `code`、恢复指引）。
- `aborted` 等其它非法终态 → HTTP 409 + 结构化错误体（不再假成功）。
- `active` 正常 finish 路径不变。
- 新增测试覆盖 expired / active / finished-retry 三路径。

### Out of Scope
- 会话过期判定逻辑本身（sweeper / token TTL）不变。
- 客户端 grape-kit 的 UI 渲染调整（依据新错误码后续迭代）。

## 验收标准

- [ ] `expired` 会话 finish 返回 409，响应含 `code` 与恢复指引，不再出现 `ok:true`。
- [ ] `aborted` 会话 finish 返回 409 结构化错误，不再假成功。
- [ ] `active` 正常 finish 行为不变（事件终态 + stage 推进 + 可选派发）。
- [ ] `finished` 会话重复 finish 保持幂等（`changed:false`），handoff 补派发语义不变。
- [ ] 新增测试覆盖上述路径，现有 takeover 测试通过。