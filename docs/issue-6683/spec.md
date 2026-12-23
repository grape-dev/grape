# Issue #6683 Spec — binding_health 巡检告警去重失效与 4 主控重复

> 承接 Issue 评论 209416450 发布的 Spec（校验通过），开发基线 `dev-zj` @ `69afda65`。

## Objective
把 binding_health 告警从「轮 × 键 × 副本全量重发」改为「状态边沿触发 + 稳态静默 + 每轮一行汇总」：
- 稳态下同一 `(repo, scene, agent)` 键 24h 内 emit ≤ 1 条；
- worker WARNING 量级从 3,504 行/小时降到 ≤146 行/小时（目标 ≈6 行/小时）；
- 新增/恢复的悬空节点仍在 1 轮（≤600s）内被观测到。

## 现状根因
1. `_sweep_state` 为进程内 dict，4 台主控各自计数各自 emit，跨进程无共享。
2. 巡检间隔 600s > 告警窗口 300s，每轮必然 emit，窗口抑制形同失效（观测 suppressed 恒 0）。
3. 明细逐键输出、无集合 diff；汇总行只统计本轮 emit 数。

## Technical Approach
1. 状态机：per key 记录 phase（unbound/recovered）、first_seen、last_emit、suppressed；首见/恢复后再现/静默期满 emit 一行 `+`，恢复到 bound 输出一行 `-`，稳态仅 suppressed++。抑制状态落 `meta` 共享存储（键 `binding_health_sweep_state`），持锁副本轮换或进程重启后读回同一基线，不按「首见」重发。
2. 窗口自洽：`sweep_alert_window()` 作为「同键最短重述间隔 = max(配置值, 巡检间隔)」下限与 24h 静默共同参与 emit 判定；24h 抑制由状态机 `last_emit` 判定。
3. TTL 由静默期派生（= 24h，来源为验收口径「同键 24h emit ≤ 1」），不再设无出处上界；容量淘汰降级为影子记录（保留 phase/first_seen/last_emit 续算静默），重建键继承先前 last_emit，不因淘汰按「首见」重发。
4. 跨副本单发：巡检整轮包裹 `cleanup.replica_lock`（MySQL GET_LOCK，name=`grape:sweeper:binding-health`）；仅持锁副本输出明细与汇总行，未持锁副本静默跳过；快速失败路径的 `alert_binding_unbound` 同样经该锁，非持有副本跳过 emit；锁不可用按既有 fail-open 放行。**生效前提**：跨进程互斥依赖 `SWEEPER_LOCK_MODE=own` 且 runtime 配置独立 DSN；legacy 模式下 `acquire()` 恒放行，退化为「每副本各发」（抑制基线仍共享，仅并发竞态无法完全消除）。
5. 计数：复用 `grape_runtime_binding_health_total`，新增 outcome `unbound_new` / `unbound_reemit` / `unbound_stable` / `unbound_reappear` / `unbound_recovered`（恢复 `-` 与恢复后再现 `+` 分列）。
6. 汇总行严格一行/轮：`binding_health sweep: N unbound key(s) new=C recovered=R stable=S emitted=E suppressed=K (Issue #5512)`，附 3 个 sample key；无 unbound 且无恢复时 0 行。

## Scope
- In：`src/domains/runtime/engine/binding_health.py`（状态机/窗口/TTL/跨副本/汇总与 diff）、`src/domains/runtime/public/__init__.py`（meta JSON 读改写原语）、`src/domains/runtime/engine/cleanup.py`（副本锁公开入口）、`docs/issue-5469/pending-values.md`（三常量语义变更登记）、`tests/runtime/test_issue_5512_binding_health.py`（新增用例）、`.github/workflows/lint.yml`（用例登记）。`service.py` 两个调用点经 API 兼容复核无需改动（`_bh` 汇总字典直接透传新字段；快速失败路径共用同一抑制状态与副本锁）。
- Out：#6684 悬空节点数据修复、unbound 判定与 120s 快速失败窗口、Loki/Grafana 采集与静默侧配置。

## 验收标准
- 同键 24h emit ≤ 1；4 副本 × 6 轮仅 1 次 emit、每轮 1 行汇总（仅持锁副本）；汇总行 suppressed>0；淘汰重建连续两轮仍静默；节点恢复绑定后仍留在 rows 时输出 `-` diff；副本轮换后继承共享基线不重发；现有用例全绿。
