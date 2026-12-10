# Issue #6204 — devops 事件缺 payload 导致 prompt 构建 KeyError 与任务静默丢失

## 需求（Requirement）

`grape-worker` / `grape-event` 近 1 小时出现 6 次

```
Pipeline enqueue: prompt build failed: 'payload'
```

对应任务不落 `agent_tasks`、不产生事件终态——**静默丢失**。根因是 devops 类事件
（A2A 交办、队列 drain 阶段由 `dispatch_info.evt` 重建的合成事件）可能不带 `payload`
键，而 `src/kernel/prompt_builder.py::build_devops_agent_prompt()` 以**裸键**读取
`evt['payload']`（同函数 `evt['repository']` / `evt['source']` 同类），缺键即抛
`KeyError('payload')`，被 `_enqueue_pipeline_task()` 的 prompt 构建 `try/except`
捕获后 `return ""`，任务行不建。

## 目标

1. `build_devops_agent_prompt()` 对 `payload` / `repository` / `source` 缺键**容错**，
   空 payload 仍构建出可执行 prompt（prompt 主体来自 A2A 上下文与 skill 上下文）。
2. 入队失败日志补齐可定位字段：`repo_key` / `issue_id` / `seq` / `event_type` /
   `agent_type` / 异常类型 / 缺失键名——不再只有裸 `'payload'`。
3. 现有行为不漂移：payload 存在时 prompt 语义与修复前一致。

## 范围

### In Scope
- `src/kernel/prompt_builder.py` → `build_devops_agent_prompt()` 的取值容错
  （`evt['payload']` / `evt['repository']` / `evt['source']` 裸读点），
  以及该函数依赖的 `_pr_number_from_event()` 的 payload 归一。
- `src/domains/runtime/pipeline/event_pipeline.py::_enqueue_pipeline_task()` 的
  prompt 构建失败分支：结构化定位日志 + 失败原因带缺失键名。
- `tests/kernel/test_issue_6204_prompt_payload_fallback.py` 回归用例。

### Out of Scope
- 不修改事件产生端（谁产生缺 payload 的事件）。
- 不做全仓 `evt[...]` 裸读大扫除；同文件其它 builder（`build_scene_recommender_prompt`
  等）的同类风险另开 Issue。
- 不改变入队成功后的调度 / 重试 / 去重语义。

## 验收标准

- [x] 无 `payload` 键的事件调用 builder 不抛 `KeyError`，且 prompt 含 Issue/A2A 段落
      与显式 `## Event Payload Missing` 标注（不静默）。
- [x] 无 `repository` / `source` 键（甚至 `repo_key` 也缺失）不抛 `KeyError`。
- [x] `payload` 为 `None` / 非 dict 时不抛 `AttributeError`（含 `_pr_number_from_event`）。
- [x] 入队失败日志含 `repo_key` / `issue_id` / `seq` / `event_type` / `agent_type` /
      `error` / `missing_key`；`_fail_event` 原因带缺失键名（不再静默丢任务）。
- [x] 现有 prompt_builder 相关测试全绿；`make lint`、`scripts/check-arch.py` 通过。

## 语料 / 凭据（复验口径）

同一日志关键字复验：`Pipeline enqueue: prompt build failed` 不再出现裸 `'payload'`，
失败行可直接按 `repo_key` / `issue_id` 定位。