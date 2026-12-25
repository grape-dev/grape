from __future__ import annotations

import os
import time

from fastapi import APIRouter

router = APIRouter(tags=["health"])

_START_TIME = time.time()


@router.get("/api/health")
async def health_check() -> dict:
    service_name = os.environ.get("GRAPE_SERVICE_NAME", "unknown")
    return {
        "service": service_name,
        "status": "ok",
        "uptime": int(time.time() - _START_TIME),
    }
