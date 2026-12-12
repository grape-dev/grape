# Issue #6683 任务拆解

- [x] T1 状态机：`_sweep_state` per-key phase/first_seen/last_emit/suppressed；emit 改边沿 + 24h 静默（`_SWEEP_SILENCE_SECONDS=86400`）。
- [x] T2 常量：`sweep_alert_ttl()` 默认 86400（上界 604800）；`sweep_alert_window()` = max(配置值, 巡检间隔)；env 名 `BINDING_HEALTH_SWEEP_INTERVAL` 统一为 `_SWEEP_INTERVAL_ENV`。
- [x] T3 淘汰影子：`_sweep_evicted` 保留 last_emit；TTL/容量淘汰后重建键续算静默，静默期满才重发。
- [x] T4 恢复边沿：`alert_binding_recovered` 输出 `-` diff；巡检 `seen` 键序对齐告警键 `(repo, scene, agent)`。
- [x] T5 跨副本单发：巡检整轮包裹 `cleanup._ReplicaLock("grape:sweeper:binding-health")`；未持锁副本 `skipped=True` 静默返回；锁异常 fail-open。
- [x] T6 汇总行：每轮 ≤1 行（仅持锁副本），含 new/recovered/stable/emitted/suppressed 与 3 个 sample key；无 unbound 且无恢复 0 行。
- [x] T7 计数：outcome 扩展 `unbound_new`/`unbound_stable`/`unbound_recovered`（复用既有 counter 锚点）。
- [x] T8 登记：`docs/issue-5469/pending-values.md` 三常量语义变更与默认值变更留痕。
- [x] T9 测试：同键 6 轮 emit=1、静默期满重发、恢复边沿与再入、淘汰重建静默、4 副本 × 6 轮单发 + 每轮 1 行汇总 + suppressed>0；现有 22 用例全绿。
