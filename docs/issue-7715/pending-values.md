# Issue #7715 待决策数值

- `events_partition_trigger_rows=<undecided: 需要生产 events 增长率与可接受启动回填窗口实测>`：
  达到该行数时启动 events 分区/归档专项（线上回填窗口超过
  `db_setup._migrate_lock_timeout()` 同样触发）。
- `events_archive_retention_days=<undecided: 需要业务保留期要求>`：events 归档批次的
  保留天数，沿用 Issue #542 后续任务，不在本单实现。
- `_BACKFILL_BATCH_SIZE=1000`：已对齐 `db_setup._backfill_in_batches` 默认台账口径，
  不再属于待决策项。
