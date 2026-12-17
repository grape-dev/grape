# Plan: Issue #6508 — 活跃 successor 会话守卫

## 根因
`remove_issue_worktree_if_pushed`（task_terminal 清理）只做「脏树存档 → 远端核对 →
删除」，不检查同工位是否有其他在飞任务。同 Issue 同 PR 工位上 successor coding 会话
运行中时，前一任务的终态清理把目录整体删除，正在编辑的文件随目录消失。

## 方案
### M1 复用统一在飞谓词
`repogit._workspace_in_flight_state(...)` 是 `workspace_in_flight` 的单次探测详情：
一次取齐「未退出子进程 / 有效租约（持有者非自身）/同工位 dispatched·running 兄弟任务」
判据，返回在飞原因与 successor 任务 id，调用方不再对同一工位重复探测租约/DB。
`repogit.defer_workspace_reset_if_in_flight(repo, agent, issue, task_id, pr, reason)`：
- 以 `exclude_task_id=task_id` 调详情探测（排除当前任务自身），`collect_successors=True`
  取齐原因；
- DB 探测异常按 fail-closed 视为在飞，守卫照此推迟；
- 命中 → 写推迟记录 + 结构化 WARNING，返回 True；未命中返回 False。

### M2 入口接线
- `remove_issue_worktree_if_pushed`：目录存在后、任何归档/删除前调用 M1，命中即 return
  False（脏文件原样保留，避免对在飞目录做证据快照）。
- `cleanup_issue_worktree`：仅当 `task_id` 非空且非 `force` 时再调用 M1，作为
  「守卫 → 删除」之间的二次确认；无 `task_id` 的巡检/清扫入口由其上游 issue 级活跃
  集合拦截，`force=True` 为人工显式重置，均不改变既有语义。

### M3 推迟记录
`worktree_guard.record_deferred_reset` 落
`{archive}/{issue}/<agent>[-pr-<p>]-reset-deferred.json`（原子写、0600、PR 隔离）：
`reset_deferred/worktree_reset/worktree/reason/active_sessions/deferred_at/
scheduled_reset_trigger/deferred_until/task_id`。
- `scheduled_reset_trigger` 记录实际执行重置的触发口径：存在 successor 时为
  `successor_session_terminal`；仅子进程存活为 `child_process_exit`；他人租约为
  `lease_expiry`；DB/租约探测异常为 `patrol_ttl`。
- `deferred_until` 只承载可观测上界：存在有效租约时为到期 ISO 时间，否则 `null`
  （不再混入哨兵字符串）。
- 重置成功（目录移除）后 `clear_deferred_reset_record` 清除；终态清理与巡检 TTL
  僵尸回收两条执行路径都清除，避免陈旧记录。

## 风险
- 竞态：守卫在删除前执行，带 `task_id` 的清理入口做二次确认缩小窗口；跨进程派发
  竞态最终由 successor 复用闸门（#6118）与巡检兜底。
- 记录膨胀：每工位一份覆盖写，随重置清除；无独立清理任务。
- DB 不可用：fail-closed 保留现场，宁可残留不误删。