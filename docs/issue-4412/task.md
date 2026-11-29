# Issue #4412 任务拆解（Task）

- [x] 新增 `stall_observe.py`：阻塞分类 / 三分进展 / stalled 判定 / 通知 / 时间线 / 重试预览。
- [x] `fail_task` 接入阻塞分类：401/403/缺配置置 `blocked` 终态 + 结构化原因。
- [x] `blocked` 纳入任务终态（`task_states`），事件侧级联映射 failed/-1（`cascade`）。
- [x] 调度器追加 `sweep_stall_observability`：有效进展判定 + 幂等留痕 + 通知（不重派）。
- [x] 可观测性三视图接入：`/{issue_id}/pipeline`、Issue 详情（内嵌 pipeline）、仓库级
      `/{owner}/{repo}/{number}/pipeline` 均叠加 `observability`（阻塞原因、阶段链、
      最后有效进展、心跳）；`review_status=blocked` 由 attach 路径真实可达。
- [x] 重派回执追加 `retry_preview`（基于被取代的旧任务生成，历史 attempt 不丢）；
      `retry_idempotency_key` 消费于重试时间线幂等留痕（runtime_retry）。
- [x] 测试：`tests/runtime/test_issue_4412_stall_observe.py`（37 用例）。

## QA 第二轮修复（PR #2276）

- [x] Spec-P1：`complete_task` 终态保护纳入 `blocked`——迟到成功上报（含结构化
      产出 override 路径）不得把 blocked 改写回 completed。
- [x] Spec-P2：可观测性接入 Issue 详情（`issues_detail` 内嵌 pipeline）与仓库级
      `/pipeline`；`derive_review_status` 的 blocked 分支经 attach 路径可达。
- [x] Spec-P3：`retry_preview` 由**旧任务**快照生成（`prior_task`），`historical_attempts`
      保留、`redo.task_id` 指向新任务；幂等键落 `(repo_key, idempotency_key)` 唯一索引。
- [x] Spec-P4：`_phase_chain` 纳入 blocked 终态——已达阶段 completed，不再固定
      queued active。
- [x] Spec-兜底：sweep 对未 stalled 的 running 任务扫描错误流，阻塞类错误 ≤ 一个
      巡检周期内留痕/通知（只观测，不写终态；终态仍由 fail_task 权威落 blocked）。
- [x] Spec-信号：`log_connected` 需消息流证据（不再 `stream_ended` 恒真）；
      stalled reason 按信号源分档（heartbeat / log / none）。
- [x] Spec-统计：running 任务的 stalled/疑似阻塞时间线 `status=running`（非终态），
      不污染失败节点/红卡统计。
- [x] Standards-S1：终态清单单源收敛——`routes/tasks.py` 用 `service.
      TASK_TERMINAL_STATUSES`；`mgmt/org_dispatch.py` 用 `kernel.task_states`；
      `routes/issues.py` statuses 过滤集合补 `blocked`。
- [x] Standards-封装：API 层不再 import engine 私有 `_load_task_messages/_runtime_for`
      ——读侧下沉 `domains.runtime.public`（`latest_task_messages`/`runtime_snapshot`）。
- [x] Standards-重复：`_BLOCKED_ERROR_CODES` 单源（`stall_observe.BLOCKED_ERROR_CODES`）；
      blocked/stalled 诊断 DB 写收敛 `_append_task_error_entry` 单源。
- [x] Standards-幂等：`maybe_handle_blocked_failure` 尊重诊断写入结果——同轮次已
      收口则跳过重复留痕/通知。
- [x] Standards-静默失败：`_load_task_messages` 异常落日志。
- [x] Standards-风格：新增文件补末尾换行。
- [x] 回归：`test_repogit` / `test_issue_3482_workspace_order` / `test_issue_2245_git_writable`
      + 业务回归（见 PR 评论证据）。

## QA 第三轮修复（PR #2276）

- [x] Required：`mgmt/org_dispatch.py` 真正消费 `kernel.task_states.TERMINAL_TASK_STATUSES`
      ——`_terminal_status_for` 的 `task_terminal` 分支与 `_refresh_targets_from_issues`
      失败收口集合均纳入 `blocked`；阻塞子任务收口为 target `failed`（可经 retry 重试），
      不再等 2h 超时。
- [x] Standards：`event_store.py` 的 `_TERMINAL_TASK_STATUSES` 收敛为 kernel 单源别名，
      删除本地字面量副本。
- [x] Standards：`public.latest_task_messages` 查询异常补 `log.warning`，不再静默 `[]`。
- [x] 判断项：`routes/issues.py` `my_issues` 的 `statuses=blocked` 作用于 `issue.status`
      而该列不落 blocked —— 代码注释明确说明语义（blocked 经 pipeline/detail 的
      `review_status` 暴露），白名单保留仅为兼容传参不报 422。
- [x] 低危：`_latest_blocking_error` 向前扫描最近 error 消息，避免更早的 401/403 被
      最新无关错误遮蔽。
- [x] 测试：`tests/mgmt/test_org_dispatch.py` 新增 blocked 子任务终态化用例
      （`task_terminal` 与 `issue_done` 两条收口路径）。

## QA 复评修复（PR #2276，head 93dfcb8d5 复审）

- [x] Standards/Spec Required（同一根因）：`event_store._non_replayable_task_statuses`
      显式排除 `blocked`（与 failed/timeout_failed 同组），blocked 任务不再被判
      「不可重放终态」而被 A2A 投递静默 skipped，恢复 Spec「修复后一键重试」；
      `tests/runtime/test_issue_2508_terminal_replay_and_auth.py` 补
      `test_blocked_task_keeps_retry_semantics` 回归用例。
- [x] Spec 部分：明确「≤5 分钟进入 blocked 终态」口径——终态由 `fail_task` 收口，
      sweep 对**仍在运行但错误流已出现阻塞类错误**的任务只在 ≤1 巡检周期内留痕/
      通知（可观测提示，不自动终态化），避免误判可能自愈的运行中任务；spec.md 已同步。
- [x] Standards 判断项：`_observe_blocked_error_stream` 幂等键改为
      task+error_code+本轮运行（started_at），同类错误循环刷日志时同一轮只告警一次；
      单测补「不同时间戳同类错误不重复通知」断言。
