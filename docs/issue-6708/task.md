# Task breakdown — Issue #6708

- [x] opencode 共享库保留/回收模块（session 级联删子表、checkpoint、VACUUM、备份、失败上报）
- [x] 接入 worker sweeper（`sweep_disk_retention_once`），失败不摘流
- [x] opencode 体积/WAL/增长/失败快照并入心跳
- [x] 进程内 `RotatingFileHandler`（maxBytes/backupCount）+ 重定向 worker.log copytruncate
- [x] 探活失败 reason 归一（enospc/disk_io_error/edquot/other）
- [x] host+engine+reason 观察窗口内同原因只完整告警一次，其余累计计数
- [x] 单测：opencode 回收/阈值/失败上报、worker.log 轮转、探活归因限流
- [x] 回归：state_db_maintenance / 6132 容量 / 3928 / 4346 / 2933 / 日志去重全绿