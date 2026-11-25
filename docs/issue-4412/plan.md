# Issue #4412 方案设计（Plan）

## 核心模块

新增 `src/domains/runtime/engine/stall_observe.py`（纯函数优先，便于单测）：

1. `classify_blocking_error`：401/403/缺配置/工作区失败 → 结构化 `blocked_reason`
   （kind/http_status/error_code/message/phase/agent_type/engine/fix_hint/retryable）。
2. `compute_progress_snapshot`：三分进展（设备健康 / 日志连接 / 有效进展）+ 阶段链
   （排队→已领取→工作区→CLI→等待模型→工具执行）+ 最后有效进展 + 心跳。
3. `evaluate_stall`：仅按有效进展信号判 stalled；`effective_threshold` 对长耗时工具
   命令放大阈值（默认 4x）。
4. `record_observability_timeline`：events 表写 `runtime_blocked` / `runtime_stalled`
   时间线（idempotency_key 幂等）。
5. `dispatch_observability_notification`：Issue 归属人扇出（会话内/IM/通知中心）+
   仓库群兜底，全 best-effort。
6. `build_retry_preview` / `retry_idempotency_key`：重试保留/重做范围与幂等键。
7. `maybe_handle_blocked_failure`：`fail_task` 收口钩子（诊断 + 时间线 + 通知，幂等）。
8. `sweep_stall_observability`：调度器静默停摆巡检（只观测/留痕/通知，不重派）。

## 接入点

- `engine/service.py::fail_task`：阻塞类错误分类后任务终态置 `blocked`；收口钩子留痕/通知。
- `kernel/task_states.py`：`blocked` 纳入任务终态；`cascade.py` 映射事件侧为 failed/-1。
- `engine/scheduler.py`：调度循环追加 `sweep_stall_observability`（与 #2793 重派职责分离）。
- `api/pipeline_status.py` + `domains/runtime/public`：新增 `observability`
  （blocked_reason/阶段链/有效进展/心跳），Issue 详情与流水线视图共用。
- `domains/runtime/routes/events.py`：重派成功回执追加 `retry_preview`。

## 配置

- `RUNTIME_STALL_TIMEOUT` / 配置文件 `stall_timeout_sec` / per_skill / per_repo
  （结构同 `task_timeout`）解析阈值；默认 600s。
- `RUNTIME_STALL_OBSERVE_ENABLED`、`RUNTIME_BLOCKED_OBSERVE_ENABLED` 总开关（默认开）。

## 风险与取舍

- 不新增 events.status 枚举：blocked 任务的事件仍记 failed（仅任务态新增 blocked），
  避免状态机/去重/展示扩散；UI 通过 `review_status=blocked` + `observability.blocked`
  识别。
- 通知/时间线/巡检全部 best-effort，失败只告警不阻断失败主路径与流水线响应。
- 同一轮次（started_at + attempts）阻塞/停摆只留痕一次，防通知风暴。
