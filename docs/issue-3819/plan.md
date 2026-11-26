# Plan: Issue #3819 — tool_finish 工具名归因与 toolCallId 关联

## 方案概述（与已发布 Spec 一致）

`tool_finish` 事件 data 由 str 改 dict `{text, tool, tool_call_id}`；三适配器 + 沙箱 wrapper 复用同一取名口径：缓存 → title 解析 → title 原文 → `unknown`。

## 实现路径

1. **公共 helper（新增 `src/domains/runtime/agents/acp_tool_names.py`）**
   - `ACPToolNameCache`：任务实例作用域 `toolCallId → tool_name`（FIFO 防无界增长，实例销毁即清理）。
   - `resolve_tool_name(cached, title)`：缓存 → `_tool_name_from_title(title)` → title 原文 → `unknown`。
   - `_tool_name_from_title` 迁入本模块作为唯一实现，`acp_client.py` re-export 保持 hermes/hwcloud/aishell 旧 import 路径兼容。
   - 该模块不 import 任何 src 模块（避免 check-arch R5 新增环）。

2. **三适配器（落点随基线单源化调整）**
   基线已把 ACP 客户端机制（`_ACPSimpleClient` / `handle_line` / `tool_call_update` 分派）单源到
   `agents/acp_client.py`，hermes / hwcloud 只留薄子类。口径落在**共享基类**（一处改动覆盖两适配器），
   aishell 因自持 `_handle_notification` 覆写在自身适配：
   - `acp_client._ACPSimpleClient.__init__` 挂 `self._tool_name_cache = ACPToolNameCache()`（client 每次执行新建 → 任务级生命周期）。
   - `tool_call` 分支：解析出工具名后 `remember(tool_call_id, name)`；`_process_tool_call` 默认实现 emit 的 tool_use 带 `tool_call_id`（hwcloud 原缺失，补齐）。
   - `tool_call_update` 分支：取名 `resolve_tool_name(cache.lookup(id), title)`；空名恒回落 `unknown`（杜绝双空格）；`tool_finish` 事件 data 改 dict `{text: "Tool X failed", tool: X, tool_call_id: id}`；aishell 覆写同口径。

3. **沙箱路径（acp_wrapper.py 独立实现同口径 + executor.py 消费对齐）**
   - `acp_wrapper.py` 是沙箱内独立脚本（零 src 依赖）：在 `ACPWrapper` 实例上挂 `_tool_name_cache` dict，`tool_call` remember、`tool_call_update` 按同优先级取名；`emit_tool_use`/`emit_tool_finish` 增加 `tool_call_id`/`tool` 字段透传。
   - `executor.py` NDJSON 消费分支：`tool_use` 透传 `tool_call_id`；`tool_finish` 由 str 改 dict `{text, tool, tool_call_id}`，与适配器输出契约一致。

4. **下游透传（task_log_stream.py + direct_executor.py）**
   - `_to_payload`：`tool_use` 与通用 dict 分支补 `tool_call_id` 透传（仅新增字段，不改既有字段语义）。
   - `direct_executor.py` 流日志：`tool_finish` 分支打印 dict 的 `text` 字段，保持 `tool_finish: Tool X failed` 文案可 grep。

4b. **持久化回源（审查 Required 1，方案①）**
   - `task_messages` 增 `tool_call_id` 列：新装库走 `runtime/schema_ddl._TASK_MESSAGES_DDL`，存量库走登记式迁移
     `runtime/migrations/task_messages_tool_call_id.py`（version `202611260004`——arch 线已占用 `202611250001..015`（015 归 #4374），base(weekly-13)
     另占 `202611260001`（org 场景 vod 节点补建）与 `202611260002`（官方 org 场景模板刷新），
     #4445 改号占 `202611260003`，本迁移按日期+序号顺延取 004）。
   - `_normalize_message` / `report_messages` 落库 / `list_task_messages` / `list_task_messages_recent` 全链路透传，
     SSE 存量补发、跨 master DB 尾随与 `GET /messages` 回源与实时 fanout 同字段（旧行空串，前端按可选字段处理）。

## 下游消费点兼容性核对结论（沿用上轮已核对结论）
- `agent.py` 批量上报：`batch.append({"type", "data"})` 对 dict 透传，安全。
- `service._normalize_message`：dict data 取 `tool`/`text|content` → 工具名落 `task_messages.tool` 列、文案落 `content` 列，安全。
- `checkpoint.feed`：`_clip` 对 dict 走 `str()` 截断，安全。
- `compact_messages`：仅对 `tool_use` dict 取 tool，其余类型忽略，安全。
- `stream_ended_normally`：只看 type/content 列，安全。
- 前端：payload 仅新增字段，未知字段忽略，安全。

## 测试计划
新增 `tests/runtime/test_issue_3819_tool_finish_attribution.py`：
- 三适配器 × {completed, failed} × {缓存命中, 缓存未命中} 用例；
- 双 client 实例隔离（不跨任务串名）；
- acp_wrapper（monkeypatch emit_* 捕获）缓存命中/未命中；
- `_to_payload` tool_use/tool_finish 的 `tool_call_id` 透传；
- 既有测试回归：`tests/runtime/test_hermes_acp_tool_call_input.py`、`test_hwcloud_acp.py`、`test_executor_acp_dispatch.py` 等。
