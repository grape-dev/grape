# Issue #6683 任务拆解

- [x] T1 状态机：per-key phase/first_seen/last_emit/suppressed；emit 改边沿 + 24h 静默（`_SWEEP_SILENCE_SECONDS=86400`）；状态落 `meta` 共享存储（`binding_health_sweep_state`）。
- [x] T2 常量：`sweep_alert_ttl()` 由静默期派生（= 24h，来源为验收口径，不再 env 化/无出处上界）；`sweep_alert_window()` = max(配置值, 巡检间隔) 接入静默下限；env 名 `BINDING_HEALTH_SWEEP_INTERVAL` 统一为 `_SWEEP_INTERVAL_ENV`。
- [x] T3 淘汰影子：影子保留 phase/first_seen/last_emit；TTL/容量淘汰后重建键继承先前 last_emit 续算静默，suppressed 分支不再把 last_emit 归零，淘汰重建连续两轮均静默。
- [x] T4 恢复边沿：`alert_binding_recovered` 输出 `-` diff；巡检按「本轮是否仍 unbound」判定恢复（键仍在 rows 但已 bound 也输出 `-`），淘汰影子中的 unbound 恢复同样补 `-`。
- [x] T5 跨副本单发：巡检与快速失败 emit 均经 `cleanup.replica_lock("grape:sweeper:binding-health")`；未持锁副本跳过 emit；锁异常 fail-open。生效前提：`SWEEPER_LOCK_MODE=own` + runtime 独立 DSN。
- [x] T6 汇总行：每轮 ≤1 行（仅持锁副本），含 new/recovered/stable/emitted/suppressed 与 3 个 sample key；无 unbound 且无恢复 0 行。
- [x] T7 计数：outcome 扩展 `unbound_new`/`unbound_reemit`/`unbound_stable`/`unbound_reappear`/`unbound_recovered`（复用既有 counter 锚点）。
- [x] T8 登记：`docs/issue-5469/pending-values.md` 三常量语义变更与默认值变更留痕。
- [x] T9 测试：同键 6 轮 emit=1、静默期满重发、恢复边沿与再入、淘汰重建连续两轮静默、节点仍在 rows 时恢复、4 副本 × 6 轮单发、副本轮换继承共享基线、legacy/own 锁语义；25 用例全绿。
- [x] T10 CI：`.github/workflows/lint.yml` 登记本套件 pytest step。