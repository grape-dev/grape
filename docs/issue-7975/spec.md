# Spec: Issue #7975 — 清零 insight 域 pgconn 主库直连风险

## Objective

将 `dashboard.py` / `latency.py` 中访问 insight 域表（`obs_llm_usage`、`api_latency_log`）的 5 处进程主库直连迁至既有域通道，使 `scripts/pgconn_baseline.json` 中 `risk_domains["insight"]` 从 5 归零，并消除 async 路径上的同步 `db_lock` 阻塞。

## Scope

- `src/domains/insight/routes/dashboard.py`：`get_efficiency_board` 的 `obs_llm_usage` 聚合读改走 `src.kernel.bulk_read.reader("insight")`；任务回链与内存聚合移出 `db_lock` 块。
- `src/domains/insight/routes/latency.py`：`_maybe_cleanup` 与 `report_latency` 的读写迁至 `src.kernel.owner_db.db_pair("insight")`；同步 DB 操作整体下沉同步函数并由 `asyncio.to_thread` 调用。
- 重生成 `scripts/pgconn_baseline.json` 与 `configs/async_blocking_baseline.json`。

## Success Criteria

- `python3 scripts/scan_pgconn.py --check` 通过，`risk_domains["insight"] == 0`
- `python3 scripts/check_async_blocking.py` 通过，基线不含 dashboard/latency 目标条目
- 看板统计口径、异常降级与 `/api/latency/report` 返回结构、6h 节流与清理语义不变
- SQLite 单库与 MySQL 分库通道兼容，现有关联测试通过并有迁移路径测试