# Plan: Issue #6563 — a2a_event 身份契约

## 方案

在 `a2a_event` 的 `payload` 中维护两个一等字段（表结构不变，避免迁移）：

| 字段 | 语义 | 写入来源 |
|------|------|---------|
| `source_agent` | 移交/派发来源 agent | 显式入参 → payload → 源事件 `agent_type` |
| `target_agent` | 本次交办目标 agent | 本次派发目标，恒等于 `agent_type` |

`title` 只承载 Issue 标题：链路语义由字段表达，标题不再拼接来源/场景/节点。

## 改动落点

1. `src/domains/runtime/a2a_event_identity.py`（新增）：`annotate_a2a_identity`
   写入侧补齐字段，`read_a2a_identity` 读取侧兜底推断。
2. `src/domains/runtime/event_store.py`：`append_event` 与
   `append_queued_a2a_event` 在落库前对 `a2a_event` 调用 `annotate_a2a_identity`，
   覆盖 API / 跨流水线 / 排队 / 补发等所有写入口。
3. `src/domains/runtime/routes/webhook.py`：`/api/a2a/status` 的 events[] 增加
   `summary`/`source_agent`/`target_agent`；跨流水线 a2a_event 标题兜底由
   `Cross-pipeline A2A → <node>` 改为 `A2A: <node>`（占位可被回填）。
4. `src/domains/runtime/routes/events.py`：list/detail 透出
   `source_agent`/`target_agent`，历史事件按 `agent_type` 兜底。
5. `src/domains/runtime/pipeline/title_backfill.py`：`Cross-pipeline handoff` /
   `Cross-pipeline A2A` 前缀纳入占位判定，遗留链路文案标题回填为 Issue 标题。

## 关键决策

- **新增字段而非改表**：消费方只读 payload/响应，前端与历史行无需迁移。
- **来源取源事件 agent_type**：`source_seq` 是既有结构化交棒字段，推导稳定；
  显式传入优先，保证多跳链可控。
- **title 单一职责**：标题被回填机制改写，不能作为稳定判据；判重必须看字段。

## 风险

| 风险 | 缓解 |
|------|------|
| 写入多路径漏补字段 | 收敛到 `append_event` / `append_queued_a2a_event` 两个落库收口 |
| 历史事件无字段 | 读取侧兜底，缺失返回空串不报错 |
| 标题语义变更影响展示 | 标题仍为可读 Issue 标题，占位前缀兼容回填 |