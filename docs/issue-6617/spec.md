# Spec: Issue #6617 — 沙箱任务 event_seq 落入非 live 序号域

## Objective

沙箱任务回写 `agent_tasks.event_seq` 时写入本部署 events 表不存在的序号（如
`t_41647e3af2a9` 的 `900044563`），导致 `events detail` 恒 404，审计定位链只剩
`task_id`。修复目标：

- 沙箱执行路径落库前用 `is_live_event_seq` 校验 `event_seq`；非 live 值置 0，
  原值另存 `sandbox_local_seq`，原因记 `seq_domain_mismatch`。
- `events detail` 对不存在 seq 支持可选 `task_id` 反查回退，回退失败返回结构化 404。
- 不改变 autopilot 合成 seq（高位命名空间、设计上不写 events 表）的既有语义。

## Scope

In scope：`src/domains/runtime/engine/service.py`（入队写边界）、
`src/domains/runtime/pipeline/event_pipeline.py`（direct / 失败快照写边界）、
`src/domains/runtime/event_store.py`（校验/归一工具）、
`src/domains/runtime/routes/events.py`（detail 回退）、
`src/domains/runtime/schema_ddl.py` 与 `src/domains/runtime/migrations/`（审计列）。

Out of scope：#6497/#6606（A2A cross-segment 900M seq 归一）、#6573（合法 live seq 指错
事件）、#4809、#6089，以及沙箱平台侧序号生成。

## Acceptance Criteria

- 沙箱任务 `event_seq` 属 live 域且 `events detail --seq` 可解析；非 live 值不落库。
- 非 live 值原值保留在 `sandbox_local_seq`，并标记 `seq_domain_mismatch`；
  入队、direct、失败快照三个写入口共用同一校验口径。
- `events detail` 404 支持 `task_id` 回退，行为与返回结构一致。
- 新增单测覆盖域校验与 detail 回退；现有测试全部通过。