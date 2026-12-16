# Plan — Issue #6708

## 设计决策
| 决策 | 选择 | 理由 |
|------|------|------|
| opencode 空间回收 | 保留窗口 + 级联删子表 → checkpoint → 按水位 VACUUM | 降锁与 I/O 抖动；不做删库重建（opencode 不会自动重建 schema） |
| 删除安全 | 保留最近 N 会话 + 活跃白名单 + 空闲下限 | 避免删活跃/近期会话 |
| worker.log 轮转 | 进程内 RotatingFileHandler + 重定向日志 copytruncate | 重定向 fd 无法被 handler 重开，copytruncate 是标准做法 |
| 探活归因/限流 | reason 归一 + host/engine/reason 窗口去重（复用 `log_dedupe`） | 冷却到期不等于要重复告警；摘流语义不变 |

## 落点
- 新增 `src/domains/runtime/engine/opencode_state_maintenance.py`：保留/回收/VACUUM/失败上报、
  体积/增长/WAL/失败快照；复用 `state_db_maintenance` 的连接/锁/备份/checkpoint 原语。
- `src/domains/runtime/engine/cleanup.py`：`sweep_disk_retention_once` 接入 opencode 回收与
  worker.log 轮转；失败不摘流（锁/活跃会话多为瞬时）。
- `src/domains/runtime/engine/state_db_maintenance.py`：把 opencode 快照并入心跳指标。
- `src/kernel/worker_log_rotation.py`：`RotatingFileHandler` 工厂 + copytruncate。
- `src/kernel/config.py`：文件 handler 改为按大小轮转（`WORKER_LOG_MAX_BYTES/BACKUP_COUNT`）。
- `src/domains/runtime/engine/backend_health.py`：`classify_probe_failure_reason` + 告警去重 +
  失败计数快照；`ENGINE_BACKEND_DEGRADED/CIRCUIT_OPEN` 走去重出口。

## 测试 seam
- opencode 回收：`check_state_db_size` / `prune_and_vacuum`（真实 sqlite 临时库）。
- 日志轮转：`rotate_copytruncate` / `build_rotating_handler`（真实文件）。
- 探活限流：`_emit_probe_warning` + `classify_probe_failure_reason`。