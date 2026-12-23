# Issue #7179 待决策数值（pending-values）

落地来源：MR !4448 第 1 轮架构自报 B2（Critical）占位法整改——报告发布单槽
合并（`src/domains/runtime/report_slot_merge.py`）4 个数值无五源。
登记规则：每条记录取值位置（文件:行）、当前临时工作值、定案所需证据；定案后
本节保留定案记录，代码注释同步更新。

## 待决策数值

- `DEFAULT_WAIT_SECONDS = 5.0`（`src/domains/runtime/report_slot_merge.py`
  定义处，env `GRAPE_REPORT_SLOT_WAIT_SECONDS` 可覆盖）：
  <undecided: 需要上游评论写入 p95 耗时实测来收敛
  （过大拖慢调用方，过小并发发布被误判冲突）>。当前 5.0 为临时工作值。

- `DEFAULT_STALE_PENDING_SECONDS = 600.0`（同上定义处，env
  `GRAPE_REPORT_SLOT_STALE_PENDING_SECONDS` 可覆盖）：
  <undecided: 需要发布耗时分布与崩溃残留观测频率实测来收敛
  （过大崩溃后同槽长时间不可用，过小正常发布被误抢）>。当前 600.0 为临时工作值。

- `DEFAULT_RETENTION_SECONDS = 86400.0`（同上定义处，env
  `GRAPE_REPORT_SLOT_RETENTION_SECONDS` 可覆盖）：
  <undecided: 需要重复发布/对账回看窗口的实测需求来收敛
  （过大台账膨胀，过小跨长窗口的重复发布不再被去重）>。当前 86400.0 为临时工作值。

- `_PURGE_INTERVAL_SECONDS = 300.0`（同上定义处，env
  `GRAPE_REPORT_SLOT_PURGE_INTERVAL_SECONDS` 可覆盖）：
  <undecided: 需要过期槽位产生频率与清理耗时实测来收敛
  （过大过期行滞留拉长，过小发布热路径频繁带清理扫描）>。当前 300.0 为临时工作值。

- `_PURGE_INTERVAL_SECONDS = 300`（`src/domains/runtime/a2a_event_dispatch_dedupe.py`
  定义处，env `GRAPE_A2A_PURGE_INTERVAL_SECONDS` 可覆盖）：
  <undecided: 需要过期派发行产生频率与清理耗时实测来收敛
  （过大过期行滞留拉长，过小派发热路径被清理扫描拖慢）>。当前 300 为临时工作值。

- `_CREATION_BIND_GRACE_SECONDS = 2.0`（同上定义处，env
  `GRAPE_A2A_CREATION_BIND_GRACE_SECONDS` 可覆盖）：
  <undecided: 需要 append+bind 链路 p95 耗时实测来收敛
  （过大并发败者拖慢，过小正常绑定被误判崩溃残留）>。当前 2.0 为临时工作值。

- `ENGINE_ANOMALY_DEDUP_SECONDS = 300.0`（`src/domains/runtime/agents/executor.py`
  定义处，env `GRAPE_ENGINE_ANOMALY_DEDUP_SECONDS` 可覆盖）：
  <undecided: 需要同 worker/引擎/分支/退出码异常复发频率实测来收敛
  （过大淹没巡检，过小丢失重复信号）>。当前 300.0 为临时工作值。
