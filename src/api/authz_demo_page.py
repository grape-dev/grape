"""演示页路由（临时）：/authz-demo。

验证结束后删除三处：本文件、authz-demo.html、grape_server 里的 include 一行。
"""

from __future__ import annotations

import os

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter()


@router.get("/authz-demo", include_in_schema=False)
def authz_demo_page():
    page = os.path.join(os.path.dirname(__file__), "frontend", "shell", "authz-demo.html")
    if not os.path.isfile(page):
        raise HTTPException(status_code=404, detail="authz-demo.html not found")
    resp = FileResponse(page)
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp