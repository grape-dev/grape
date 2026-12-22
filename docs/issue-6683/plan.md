# Issue #6683 方案设计

## 状态机（binding_health.py）
- 抑制状态存 `meta` 键 `binding_health_sweep_state`（JSON：`state` + `evicted`），经 `runtime.public.mutate_meta_json_any` 同一事务读改写；`_sweep_state` / `_sweep_evicted` 仅在共享存储不可用时兜底。
- 每个 key：`{"phase": "unbound"|"recovered", "first_seen", "last_emit", "count", "suppressed"}`。
- emit 判定：`prior_phase != UNBOUND`（首见 / 恢复后再现）或 `now - prior_emit >= silence`（`silence = max(_SWEEP_SILENCE_SECONDS, sweep_alert_window())`）；否则 suppressed++（metrics `unbound_stable`）。
- emit 的 key 顺序统一 `(repo, scene, agent)`，巡检与明细/恢复边沿同一键比对。
- 恢复边沿：本轮不再 unbound（绑定恢复或键消失）且上一轮 phase==unbound 的键 → `alert_binding_recovered` 输出 `-` 行并翻 phase；键仍留在 rows 但已 bound 也算恢复，不依赖 `seen`。
- 淘汰：TTL 到期或容量超限时，活跃态降级为影子（`phase`/`first_seen`/`last_emit`）；重建键继承影子 last_emit，suppressed 分支同样以 `prior_emit or now` 落 last_emit，避免下一轮被判 stale 清零；静默期满或影子过期（>86400）才彻底遗忘。淘汰期间发生的恢复也补出 `-` 行。

## 跨副本单发
- `sweep_scene_binding_health` 整轮包裹 `cleanup.replica_lock("grape:sweeper:binding-health")`；`acquire()==False` → `{"skipped": True, "held": False}` 直接返回（不 emit、不递增计数）；锁基础设施异常 fail-open。
- `alert_binding_unbound` / `alert_binding_recovered` 未处于巡检锁内时自行取同一副本锁；非持有副本跳过 emit，由持有副本的巡检轮覆盖。
- **生效前提**：跨进程互斥需 `SWEEPER_LOCK_MODE=own` 且 runtime 有独立 DSN；legacy 下 `acquire()` 恒 True，抑制基线仍共享但并发竞态无法完全消除。
- 单测以可注入的 FakeLock 模拟 4 副本 × 6 轮竞争，并覆盖 legacy/own 两种锁语义与副本轮换后继承共享基线。

## 常量
- `sweep_alert_ttl()` 由静默期派生（= `_silence_seconds()` = 24h，来源为验收口径），不再 env 化或无出处上界；`sweep_alert_window()` = max(配置, 巡检间隔)，接入 emit 静默下限；`_SWEEP_SILENCE_SECONDS=86400` 为代码常量（验收口径，非配置面）。

## 观测
- 汇总行（WARNING，仅持锁副本、每轮 ≤1 行）：
  `binding_health sweep: N unbound key(s) new=C recovered=R stable=S emitted=E suppressed=K (Issue #5512) samples=[…3 个]`
- 明细仅边沿：`[binding_health] unbound + (Issue #5512): …`；恢复：`[binding_health] recovered - (Issue #5512): … unbound_duration=…s`
- Prometheus outcome 扩展 `unbound_new` / `unbound_reemit` / `unbound_stable` / `unbound_reappear` / `unbound_recovered`（复用既有 counter 锚点；恢复后再现与恢复 `-` 分列）。

## service.py 调用点
- L11507-11515：`_bh` 汇总字典直接携带新字段（new/stable/recovered/suppressed/held），现有 `log.info(f"... {_bh}")` 无需改动。
- L12071-12084（`_fail_task_binding_unbound`）：继续调用同一 `alert_binding_unbound`，自动获得边沿 + 24h 静默语义。
