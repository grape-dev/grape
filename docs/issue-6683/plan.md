# Issue #6683 方案设计

## 状态机（binding_health.py）
- `_sweep_state[key]`：`{"phase": "unbound"|"recovered", "first_seen", "last_emit", "count", "suppressed"}`。
- emit 判定：`prior_phase != UNBOUND`（首见 / 恢复后再现）或 `now - prior_emit >= _SWEEP_SILENCE_SECONDS(86400)`；否则 suppressed++（metrics `unbound_stable`）。
- emit 的 key 顺序统一 `(repo, scene, agent)`，巡检与明细/恢复边沿同一键比对（本次修复的隐性缺陷：旧巡检 `seen` 键序为 `(scene, repo, tag)`，与告警键不一致）。
- 恢复边沿：本轮 unbound 集合之外、上一轮 phase==unbound 的键 → `alert_binding_recovered` 输出 `-` 行并翻 phase。
- 淘汰：TTL 到期或容量超限时，活跃态降级为 `_sweep_evicted[key]=last_emit` 影子；重建键仍按影子 last_emit 续算静默，静默期满或影子过期（>86400）才彻底遗忘。

## 跨副本单发
- `sweep_scene_binding_health` 整轮包裹 `cleanup._ReplicaLock("grape:sweeper:binding-health")`；`acquire()==False` → `{"skipped": True, "held": False}` 直接返回（不 emit、不递增计数）；锁基础设施异常 fail-open。
- 单测以可注入的 FakeLock 模拟 4 副本 × 6 轮竞争。

## 常量
- `sweep_alert_ttl()` 默认 86400（上界 604800）；`sweep_alert_window()` = max(配置, 巡检间隔)；`_SWEEP_SILENCE_SECONDS=86400` 为代码常量（验收口径，非配置面）。

## 观测
- 汇总行（WARNING，仅持锁副本、每轮 ≤1 行）：
  `binding_health sweep: N unbound key(s) new=C recovered=R stable=S emitted=E suppressed=K (Issue #5512) samples=[…3 个]`
- 明细仅边沿：`[binding_health] unbound + (Issue #5512): …`；恢复：`[binding_health] recovered - (Issue #5512): … unbound_duration=…s`
- Prometheus outcome 扩展 `unbound_new` / `unbound_stable` / `unbound_recovered`（复用既有 counter 锚点）。

## service.py 调用点
- L11507-11515：`_bh` 汇总字典直接携带新字段（new/stable/recovered/suppressed/held），现有 `log.info(f"... {_bh}")` 无需改动。
- L12071-12084（`_fail_task_binding_unbound`）：继续调用同一 `alert_binding_unbound`，自动获得边沿 + 24h 静默语义。
