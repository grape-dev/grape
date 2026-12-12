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
1. 状态机：per key 记录 phase（unbound/recovered）、first_seen、last_emit、suppressed；首见/恢复后再现/静默期满 emit 一行 `+`，恢复到 bound 输出一行 `-`，稳态仅 suppressed++。
2. 窗口自洽：`sweep_alert_window()` 语义改为「同键最短重述间隔 = max(配置值, 巡检间隔)」；24h 抑制由状态机 `last_emit` 判定。
3. TTL 默认 3600 → 86400（对齐 24h 静默），上界放宽至 604800；容量淘汰降级为影子记录（保留 last_emit 续算静默），不因淘汰按「首见」重发。
4. 跨副本单发：巡检 emit 路径包裹 `cleanup._ReplicaLock`（MySQL GET_LOCK，name=`grape:sweeper:binding-health`）；仅持锁副本输出明细与汇总行，未持锁副本静默跳过；锁不可用按既有 fail-open 放行。
5. 计数：复用 `grape_runtime_binding_health_total`，新增 outcome `unbound_new` / `unbound_stable` / `unbound_recovered`。
6. 汇总行严格一行/轮：`binding_health sweep: N unbound key(s) new=C recovered=R stable=S emitted=E suppressed=K (Issue #5512)`，附 3 个 sample key；无 unbound 且无恢复时 0 行。

## Scope
- In：`src/domains/runtime/engine/binding_health.py`（状态机/窗口/TTL/跨副本/汇总与 diff）、`docs/issue-5469/pending-values.md`（三常量语义变更登记）、`tests/runtime/test_issue_5512_binding_health.py`（新增用例）。`service.py` 两个调用点经 API 兼容复核无需改动（`_bh` 汇总字典直接透传新字段；快速失败路径共用同一抑制状态）。
- Out：#6684 悬空节点数据修复、unbound 判定与 120s 快速失败窗口、Loki/Grafana 采集与静默侧配置。

## 验收标准
- 同键 24h emit ≤ 1；4 副本 × 6 轮仅 1 次 emit、每轮 1 行汇总（仅持锁副本）；汇总行 suppressed>0；新增/恢复 1 轮内出 `+`/`-` diff；现有用例全绿。
