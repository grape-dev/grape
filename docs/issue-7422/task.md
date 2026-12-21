# Issue #7422 — 任务拆解

- [x] T0 R0 只读锁库实测证据采集（秘密不改动生产目录，只读探测 + 临时副本复现）
- [x] T1 新增 runtime 域 `lock_store.py`：只读判定、worker 本地可写降级库、降级态
- [x] T2 runtime 锁原语接降级库（`distributed_lock_store_state` 暴露降级事实）
- [x] T3 branch_guard 锁库只读出口：显式 DEGRADED + `lock_store_readonly` 双通道
- [x] T4 审计白名单登记 `branch_guard_fail_open`（与 #7196 同通道）
- [x] T5 R4 三变体回归测试（只读锁库 / 表缺失 / 正常可写）
- [x] T6 回归既有分支守卫测试套件（#993/#2028/#2706/#2890/#2923/#4963/#6075）
