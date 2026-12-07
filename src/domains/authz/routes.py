"""authz 域 · HTTP 路由（第 5 进程 :38085）。

E2：判定面（check / check_batch）；配置面在 E3 补齐。
契约：响应带 `contract_version`；判定不可用 → 503（fail-closed）。
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.contract_versioning import CONTRACT_VERSION
from src.domains.authz import db, service

router = APIRouter(tags=["authz"])


class CheckRequest(BaseModel):
    subject: str
    capability: str
    scope: str
    actor: str | None = None
    credential: dict | None = None
    task_id: str | None = None


class CheckBatchRequest(BaseModel):
    items: list[CheckRequest] = Field(default_factory=list, max_length=200)


def _check(req: CheckRequest) -> dict:
    payload = req.model_dump()
    res = service.decide(payload)
    service.log_decision(payload, res)
    return {**res, "contract_version": CONTRACT_VERSION}


@router.get("/health")
def health():
    """进程 + 库 + 版本；库不可用即 503。"""
    try:
        body = db.health()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"ok": False, "service": "authz", "error": str(exc)[:200]},
        )
    body["contract_version"] = CONTRACT_VERSION
    return body


@router.post("/v1/check")
def check(req: CheckRequest):
    try:
        return _check(req)
    except Exception as exc:  # noqa: BLE001 —— 判定不可用 = 503，不许放行
        return JSONResponse(
            status_code=503,
            content={"allow": False, "reason": "SERVICE_UNAVAILABLE", "error": str(exc)[:200],
                     "contract_version": CONTRACT_VERSION},
        )


@router.post("/v1/check_batch")
def check_batch(req: CheckBatchRequest):
    try:
        return {"results": [_check(item) for item in req.items], "contract_version": CONTRACT_VERSION}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(
            status_code=503,
            content={"allow": False, "reason": "SERVICE_UNAVAILABLE", "error": str(exc)[:200],
                     "contract_version": CONTRACT_VERSION},
        )