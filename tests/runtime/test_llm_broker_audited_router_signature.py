"""回归：`from __future__ import annotations` 模块里的 @audited 路由仍能注入 Request。

历史缺陷：@audited 的 wrapper 经 functools.wraps 后，FastAPI（旧版本按
wrapper.__globals__ 求值字符串注解，本模块全局没有 Request）把 request: Request
当成必填 query 参数 → 路由全量 422 missing query "request"（数据面 /route/resolve-token、
/usage、/node/presence 与管理台写接口都挂 @audited）。

修复：wrapper 显式带 __signature__（inspect.signature(fn, eval_str=True)），
注解在装饰时已是真实类型对象，任何版本 FastAPI 都不会再按字符串求值。
"""
from __future__ import annotations

import inspect

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.kernel.audit.decorators import audited


@audited
def _sync_handler(request: Request, flag: int = 0) -> dict:
    return {"sync": True, "ua": request.headers.get("user-agent", ""), "flag": flag}


@audited
async def _async_handler(request: Request) -> dict:
    return {"async": True, "ua": request.headers.get("user-agent", "")}


def _build_app() -> FastAPI:
    app = FastAPI()

    @app.post("/audited-sync-decorated")
    @audited
    def _r2(request: Request, flag: int = 0):
        return {"decorated": True, "flag": flag}

    @app.post("/audited-async-decorated")
    @audited
    async def _r3(request: Request):
        return {"decorated": True}

    return app


def test_wrappers_carry_evaluated_signature_annotations():
    for wrapped in (_sync_handler, _async_handler):
        sig = inspect.signature(wrapped)
        ann = sig.parameters["request"].annotation
        assert ann is Request, f"annotation must be Request class, got {ann!r}"
        for p in sig.parameters.values():
            assert not isinstance(p.annotation, str), p


def test_audited_route_injects_request_without_query_param():
    client = TestClient(_build_app())
    r = client.post("/audited-sync-decorated")
    assert r.status_code == 200, r.text
    assert r.json() == {"decorated": True, "flag": 0}
    r = client.post("/audited-async-decorated")
    assert r.status_code == 200, r.text
    assert r.json() == {"decorated": True}
    r = client.post("/audited-sync-decorated", params={"flag": 3})
    assert r.status_code == 200 and r.json()["flag"] == 3, r.text