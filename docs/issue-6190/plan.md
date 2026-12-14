# Plan: Issue #6190 — DEVOPS_EVENT_TYPE 对 a2a_event 复派发为空

## 根因

1. `build_task_env`（正常入队/复派发/失败快照/对话入队共用的 env 组装）不写
   `DEVOPS_EVENT_TYPE`，执行侧只在任务行 event_type 非空时才有值；复派发快照因此缺该变量。
2. 重派/排队链路的事件由 `_load_event` 等途径重建，键名是 `event_type`，而
   `_enqueue_pipeline_task` 只读 `evt["type"]`，导致任务行 event_type 落空。

## 方案

- `event_type_from_evt(evt)`：统一解析 `type` / `event_type` 两种事件键（webhook 与 DB 重建同源）。
- `build_task_env(..., event_type="")`：非空事件类型写入 env 快照，空串不写空值。
- `_enqueue_pipeline_task` / `_create_direct_task` / `_create_failed_task`：统一用上述
  解析结果落任务行快照；local direct 触发时构造的 evt 回填事件行真值（旧任务行
  event_type 为空时仍能在执行侧 env 重建出 DEVOPS_EVENT_TYPE）。
- 复派发 `_build_enqueue_kwargs(..., event_type="")` 与四处 local direct evt：一律优先用
  事件行真值，旧任务行 event_type 为空时不再把空串继续下发。
- 文档（`help/usage/agent-environment-variables.md`）：说明统一注入来源与
  `issues detail.latest_event.event_type` 反推降级边界；依赖该变量的入口技能
  （`auto-review-pr`、`qa-cli`）落地反推兜底。

## 测试

`tests/runtime/test_issue_6190_event_type_env.py`：两类事件键解析、三类入口快照注入、
空值不写、复派发 kwargs 用事件行真值兜底。