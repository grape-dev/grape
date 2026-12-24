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
