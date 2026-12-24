# Plan: Issue #6427

## 改动点

`src/api/frontend/app/src/views/ChatView.vue`

1. 新增 `msgDayOf(m)` / `msgClockOf(m)`：复用 `fmtLocalTime`（UTC → 本地
   `YYYY-MM-DD HH:mm:ss`），分别取日期段与时分段；无 `created_at` 返回空串，
   模板据此不渲染时间/分隔线（流式占位、旧数据安全降级）。
2. 消息 `v-for` 改为 `<template v-for>`：当本条日期与其前一条（首条对比空）不同时，
   插入 `.chat-day-sep` 日期分隔线；气泡内追加 `.chat-msg-time` 时分标签。
   `created_at` 取服务端 `_row_to_msg` 归一化值，刷新与历史回看天然一致。
3. 本地即时上屏的三处 push 补 `created_at: new Date().toISOString()`：
   用户消息、`finishStream` 转正气泡、`startStream.upsertBubble`；撤回原位替换时
   保留 `created_at`，避免撤回提示气泡丢失时间。
4. scoped 样式：`.chat-day-sep` 居中弱化日期；`.chat-msg-time` 气泡底部右对齐，
   用户蓝底用半透明白、撤回浅底回落 `--t3`，与现有 token 体系一致。

## 风险

- 本地 `created_at` 与服务器入库时间存在亚秒级差异；切会话/刷新后以服务端值为准，
  展示粒度到分钟，差异不可见。
- 无 `created_at` 的消息不渲染时间，不伪造。

## 测试

- `tests/js/test_issue_6427_chat_message_time.js`：格式化（同日 / 跨天 / 空值）、
  跨天分隔判定、模板时间标签与分隔线挂载、三处本地 push 携带 `created_at`。
- 回归 `tests/js/test_vue_defined_identifiers.js`（新增标识符已定义）。