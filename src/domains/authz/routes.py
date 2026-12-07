"""authz 域 · HTTP 路由（第 5 进程 :38085）。

E1 只暴露 `/health`；判定与配置接口在 E2/E3 逐步补齐。
所有业务端点都要求服务身份 + 契约版本守卫（E3 统一实现，不许逐个端点各写一套）。
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.domains.authz import db

router = APIRouter(tags=["authz"])


@router.get("/health")
def health():
    """进程 + 库 + 版本；判定不可用时这里必须是 503（fail-closed 的前置）。"""
    try:
        body = db.health()
    except Exception as exc:  # noqa: BLE001 —— 库不可用即 503，不返回 200
        return JSONResponse(
            status_code=503,
            content={"ok": False, "service": "authz", "error": str(exc)[:200]},
        )
    return body