# Issue #4295 待决策数值登记

以下数值暂无五源依据，先按占位默认运行；定案需补对应测量/压测证据后回填常量与文档。

| 数值 / 开关 | 位置 | 现状 | 缺哪种测量 |
|---|---|---|---|
| `DB_LOCK_BG_ACQUIRE_TIMEOUT_S`（默认 `300.0`，`<=0` 关闭） | `src/kernel/db_lock_metrics.py::_BG_ACQUIRE_TIMEOUT_DEFAULT_S` | `<undecided: 需要最长后台持锁时长测量>` | 后台链路持锁时长 P99/最大值（生产指标或压测），以及与 `DB_LOCK_WATCHDOG_HOLD_S` 告警语义的对齐口径 |
| `DB_LOCK_LEAK_CONFIRM_S`（默认 `30.0`） | `src/kernel/db_lock_metrics.py::_LEAK_CONFIRM_DEFAULT_S` | `<undecided: 需要扫描周期与误判容忍度测量>` | 看门狗扫描周期（`DB_LOCK_WATCHDOG_S` 默认 1s）与锁误判容忍度、自动重建的误判成本评估 |
| `DB_LOCK_LEAK_AUTO_RESET`（默认关） | `src/kernel/db_lock_metrics.py::leak_auto_reset_enabled` | `<undecided: 需要重建正确性与回滚成本评估>` | 自动重建对持有线程/等待者的影响评估与线上回滚开关演练；无证据前保持默认关 |
