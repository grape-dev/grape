# 审计日志归档与保留策略

## 目标

`audit_logs` 承接全部写接口后默认按 90 天保留（运营口径，可用 `GRAPE_AUDIT_RETENTION_DAYS` 覆盖）。保留期清理采用
**先归档、后删除**：每批从 `audit_logs` 读取 `created_at < cutoff` 的行（含
`prev_hash`/`curr_hash`），整批追加到冷归档 JSONL 并 fsync，成功后才删除对应主键，
归档写失败则不删除并上报 `on_error`。

## 归档布局

- 默认目录：`data/audit_archive/`，可用 `GRAPE_AUDIT_ARCHIVE_DIR` 指向共享存储/对象存储挂载点；
- 文件名：`audit_archive_<YYYYMMDD>.jsonl`，每行是完整审计行 JSON（含哈希链字段）；
- 写入语义：至少一次；进程崩溃可能产生重复归档行，不丢行。消费/查询归档时按
  `event_uid` 或 `(seq, curr_hash)` 去重；
- 清理批大小：`GRAPE_AUDIT_RETENTION_BATCH_SIZE`（默认 200），避免长事务持锁。

## MySQL 大表演进

当前存量 `audit_logs` 表为普通表（`audit_logs.id` 为自增主键，兼容存量库）。
归档路径上线后，主表只保留 90 天热数据；后续如需按时间分区，需在维护窗口做
`ALTER TABLE audit_logs`（PK 加入 `created_at` 并改为 `PARTITION BY RANGE COLUMNS(created_at)`），
或由运维按归档文件 + 表切换实现冷热分离。分区方案必须与 90 天保留清理同源，
避免同一时间窗被清理两次。
