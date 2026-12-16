# Spec — Issue #6708 worker 宿主磁盘容量治理

## 目标
消除 worker 根盘被 opencode 共享状态库与无轮转 `worker.log` 撑满（92%）导致的
`ENGINE_BACKEND_DEGRADED`（disk I/O error / ENOSPC）整轮摘流，保障 worker 持续认领。

## 范围
- opencode 共享库 `~/.local/share/opencode/opencode.db`：会话保留窗口、子表级联回收、
  先 `wal_checkpoint(TRUNCATE)` 再按水位 `VACUUM`；超阈值先备份再强制回收。
- `worker.log`：按 `maxBytes`/`backupCount` 轮转（进程内 handler + 重定向日志 copytruncate）。
- 引擎探活失败：按 host+engine+reason 归因，观察窗口内同原因只完整告警一次。
- 清理失败：结构化 reason/error + `metric=` 指标行，不静默。

## 非目标
- 不改 #4374 节点磁盘水位预检/派发门槛；不改 codearts per-task 与 hermes ACP state.db 既有策略。

## 验收
- opencode.db 超阈值按保留窗口回收并 VACUUM，低于阈值不动；回收失败有结构化上报；
- worker.log 超 `maxBytes` 滚动、只保留 `backupCount` 份；
- 探活失败 reason 归一为 enospc/disk_io_error/edquot/other，同原因窗口内不重复 WARNING；
- 相关单测覆盖上述四条路径且通过。