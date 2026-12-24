"""Issue #7535：insight 内部端点的同步 DB 调用必须离开事件循环.

`/internal/*` 的处理器调用的是同步 DB 服务（聚合并发扫描、长查询）。写成 `async def` 会让它
在事件循环里执行，同期所有 HTTP 请求一起等在那把 db_lock 上。FastAPI 对同步 `def` 路由的
标准处理是丢进线程池——这条守卫盯的就是「别再把它们改回 async」。
"""
from __future__ import annotations

import inspect

from src.domains.insight.routes.internal import router


def test_insight_internal_endpoints_are_sync_functions():
    endpoints = [route.endpoint for route in router.routes if hasattr(route, "endpoint")]
    assert endpoints, "insight 内部路由未挂载任何端点"
    async_endpoints = [f.__name__ for f in endpoints if inspect.iscoroutinefunction(f)]
    assert async_endpoints == [], (
        f"这些端点会在事件循环里执行同步 DB：{async_endpoints}"
    )