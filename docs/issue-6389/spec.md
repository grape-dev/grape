# Spec: Issue #6389 — a2a handoff payload.context 中的 40-hex 评论 id 被改写为被审 head sha

## 目标

`grape a2a handoff` 落库的 `payload.context` 是调用方传入的不透明文本，必须原样透传。
正文里的 40-hex 字符串可能是评论 id；派发组装不得把它归一改写为被审 PR head sha。
交付 head sha 只通过独立字段 `delivery_sha` 携带。

## 根因

`src/domains/runtime/engine/a2a_sha_authority.py::reconcile_context_sha` 在 context 中
识别「基准 sha」后，把它的全部出现替换为 `pulls get` 解析出的 head sha。
`extract_reference_sha` 在找不到基准语义线索时退回「第一个 sha 样 token」，于是裸
40-hex 评论 id 被当作基准 sha 改写成交付 sha；事件回读时评论 id 已失配。

## 行为

1. `reconcile_context_sha` 不再改写 context，正文原样返回。
2. `extract_reference_sha` 只接受紧邻「为基准/基准/base/head/sha/commit/提交」语义
   线索的 token；裸 40-hex 评论 id 不再被识别为基准 sha。
3. `delivery_sha` / `delivery_ref` / `delivery_sha_source` 等结构化字段继续落库，
   供事件详情与任务 env 消费；`context_sha` 仅记录 context 显式声明的基准 sha，作参考。
4. PR head 解析失败降级语义不变：保留 context，写「以 GRAPE_DELIVERY_SHA 为准」标注。

## 验收

- [ ] 含 40-hex 评论 id 的 context 经 handoff 后 events 回读与入参逐字一致。
- [ ] 真实 head sha 与评论 id 同时出现时互不交叉改写。
- [ ] head sha 由独立结构化字段承载，不覆盖正文。
- [ ] 既有 a2a handoff 路径与相关测试回归通过。

## 范围外

- 不改 a2a handoff 协议字段集合；不改评论创建/查询接口。
- 不做历史事件回填。