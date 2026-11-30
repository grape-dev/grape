# Plan: Issue #5108

## 单一来源

新增 `src/domains/runtime/engine/a2a_sha_authority.py`：sha 提取/短全 sha 归一、context
基准 sha 重写、payload 双 sha 字段装配、事件详情回显结构。纯函数可单测。

## 派发接入

`src/api/a2a_dispatch.run_a2a_dispatch` 在门禁/hold 之后、plugin/legacy 投递之前调用
`apply_a2a_sha_authority`：

- 解析当前 PR head（`repogit.resolve_pr_head_from_api`，有界 2 次重试，失败降级）；
- 重写 `evt/payload.context` 与 `evt["_a2a_context"]`（prompt 与事件同源）；
- `merge_event_payload(seq, ...)` 落库双 sha 与来源/时点；
- 解析成功且目标为 inspector（qa）时写入 `evt["_env_extra"]["GRAPE_REVIEW_HEAD_SHA"]`，
  direct/worker 建树与 `GRAPE_DELIVERY_SHA` 注入使用同一交付锚点。

## 生成时点

`event_store.append_event` 对带 context 的 `a2a_event` 落库 `context_generated_at`
（调用方显式值优先），作为 context sha 的生成时点；派发解析时点写
`delivery_sha_resolved_at`。

## 事件详情

`routes/events.get_event_detail` 增加 `a2a_sha_authority` 结构化回显；历史事件无字段时
不输出（兼容降级，不伪造）。

## 测试

`tests/runtime/test_issue_5108_a2a_context_delivery_sha.py`：基准 sha 识别、重写、
对齐字段、PR 查询失败权威标注、派发落库回显、`_env_extra` 交付锚点固定。
