# Issue #7976 需求文档

## 目标
消除 `/healthz`、`/readyz` 探活接口在数据库连通性探测时获取全局 `db_lock` 并同步执行 `SELECT 1` 的行为，改为通过 `src/kernel/bulk_read.reader()` 免锁只读通道在 `asyncio.to_thread` 线程内执行，避免慢查询或锁争用阻塞事件循环导致探活超时、误摘流或容器重启。

## 范围
- `src/api/health_endpoints.py`：`readiness` 的 DB 探活改走 `reader()` + `asyncio.to_thread`，移除 `db`/`db_lock` 依赖。
- `src/api/server_common.py`：`attach_health` 内 `readiness` 同样改造。
- `configs/async_blocking_baseline.json`：重新生成基线，移除两处 A6 条目。
- 保持 3 秒响应缓存、loopback 403、draining 503 短路、表探活与响应字段语义不变。

## 不在范围
- 其他 `db_lock` 使用点与写路径语义
- 三库拓扑、readiness 响应结构、契约版本

## 验收标准
- 两处 readiness 不再获取 `db_lock`，改用 `reader()` 且经 `asyncio.to_thread` 执行
- 3 秒缓存、loopback 403、draining 503、表探活与响应字段语义不变
- `python3 scripts/check_async_blocking.py` 与 `python3 scripts/check-health-contract.py` 通过
- 既有健康测试通过，并新增锁竞争/慢探测下 readiness 不阻塞事件循环的测试