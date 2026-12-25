# Issue #7976 方案设计

## 改造点
1. `src/api/health_endpoints.py`
   - 顶部补 `import asyncio`。
   - `readiness` 内 DB 探测改为闭包 `_probe_db()`：`with reader() as c: c.execute("SELECT 1"); c.fetchone()`，由 `await asyncio.to_thread(_probe_db)` 调用。
   - 移除 `from src.kernel.session_manager import db, db_lock`。
2. `src/api/server_common.py`
   - `attach_health` 内 `readiness` 同样改为 `reader()` + `await _asyncio.to_thread(_probe_db)`。
3. `configs/async_blocking_baseline.json`
   - 使用 `python3 scripts/check_async_blocking.py --update-baseline` 重新生成基线（行号漂移由工具统一刷新）。

## 语义保持
- 异常捕获、`checks`/`status`/`http_status` 赋值路径不变。
- 3 秒缓存、loopback 403、draining 503、表探活、observability/gsb 检查顺序不变。

## 测试 seam
- 经 HTTP 端点（`attach_health` 与 `install_health_endpoints` 两条装配路径）验证 `/healthz`、`/readyz`。
- 注入慢速 `reader` 与禁止进入的 `db_lock`，统计事件循环心跳次数，验证不阻塞且不持锁。
- 注入失败 `reader`，验证 503/not_ready 降级语义不变。