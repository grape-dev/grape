# Issue #5418 待决策数值（pending-values）

落地来源：MR !3290 架构守护第 1 轮 B2 数值占位条件项（A2A 目标引擎不可达
持久排队）。登记规则同 docs/issue-5490/pending-values.md：每条记录取值位置
（文件:行）、当前临时工作值、定案所需证据；定案后本节保留定案记录，代码注释
同步更新。

## 待决策数值

- `A2A_QUEUE_TTL_DEFAULT_SECONDS = 86400`
  （`src/domains/runtime/event_store.py`，常量定义处，env
  `GRAPE_A2A_QUEUE_TTL_SECONDS`）：
  <undecided: 需要目标引擎最长不可达窗口（多实例滚动升级/故障恢复时长分布
  p99）实测>。当前 24h 为临时工程占位（超 TTL 排队事件被清理；过短丢事件、
  过长积压，非 measured 值）。
- `A2A_QUEUE_RETRY_BACKOFF_DEFAULT_SECONDS = 30`
  （同上定义处，env `GRAPE_A2A_QUEUE_RETRY_BACKOFF_SECONDS`）：
  <undecided: 需要目标引擎恢复时长分布（p95）实测来收敛续投退避>。
  当前 30s 为临时工程占位（非 measured 值）。

## 代登记（归属其它 issue / PR 面）

- `_DEFAULT_DISPATCH_TIMEOUT_SECONDS = 30.0`
  （`src/api/a2a_dispatch.py`，常量定义处，env `GRAPE_A2A_DISPATCH_TIMEOUT`，
  归属 Issue #5434 持锁派发超时）：
  <undecided: 需要 bus.emit(handoff) 端到端时长分布（p99）实测>。
  当前 30s 为临时工程上限（超时语义=抛 A2ADispatchTimeout、排队 drain 侧
  回滚为 queued，非 measured 值）。
