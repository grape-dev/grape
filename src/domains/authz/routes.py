"""authz 域 · HTTP 路由（第 5 进程 :38085）。

16 个端点：
- 判定 2：check / check_batch（热路径）
- 目录 2：capabilities / registry/sync
- 主体 2：subjects / subjects/upsert
- 包 3：roles GET / PUT / DELETE
- 绑定 2：bindings GET / POST
- 默认档 2：org-default GET / PUT
- 解释 2：effective / decisions
- 运维 1：health（公开）

守卫：/v1/* 一律要求服务身份（X-Authz-Token）与契约版本（X-Contract-Version）；
两者未配置时按本地开发放行（生产必须配 env）。
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.api.contract_versioning import CONTRACT_VERSION
from src.domains.authz import db, service

public = APIRouter(tags=["authz"])
secure = APIRouter(tags=["authz"], dependencies=[Depends(lambda: None)])


def _strict() -> bool:
    return os.environ.get("GRAPE_AUTHZ_STRICT", "").strip().lower() in ("1", "true", "yes", "on")


def require_service(x_authz_token: str | None = Header(default=None, alias="X-Authz-Token")) -> None:
    expected = os.environ.get("GRAPE_AUTHZ_TOKEN", "").strip()
    if expected:
        if x_authz_token != expected:
            raise HTTPException(status_code=401, detail={"code": 401, "error_code": "AUTHZ_TOKEN_INVALID"})
        return
    if _strict():
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "AUTHZ_TOKEN_NOT_CONFIGURED",
                    "message": "生产模式必须配置 GRAPE_AUTHZ_TOKEN"},
        )


def version_guard(x_contract_version: str | None = Header(default=None, alias="X-Contract-Version")) -> None:
    if not x_contract_version:
        if _strict():
            raise HTTPException(
                status_code=503,
                detail={"code": 503, "error_code": "CONTRACT_VERSION_REQUIRED",
                        "message": f"生产模式必须带 X-Contract-Version: {CONTRACT_VERSION}"},
            )
        return
    if x_contract_version != CONTRACT_VERSION:
        raise HTTPException(
            status_code=503,
            detail={"code": 503, "error_code": "CONTRACT_VERSION_UNSUPPORTED",
                    "message": f"expect {CONTRACT_VERSION}"},
        )


secure.dependencies = [Depends(require_service), Depends(version_guard)]


def _run(fn):
    try:
        return fn()
    except HTTPException:
        raise
    except ValueError as exc:
        return JSONResponse(status_code=400, content={"error_code": str(exc)[:120]})
    except Exception as exc:  # noqa: BLE001 —— 判定/存储不可用 = 503，fail-closed
        return JSONResponse(
            status_code=503,
            content={"error_code": "SERVICE_UNAVAILABLE", "message": str(exc)[:200],
                     "contract_version": CONTRACT_VERSION},
        )


# ---------------------------------------------------------------- 模型

class CheckRequest(BaseModel):
    subject: str
    capability: str
    scope: str
    actor: str | None = None
    credential: dict | None = None
    task_id: str | None = None


# <undecided: 需要单次判定批大小分布实测>；未配置时不设批大小上限。
def _env_positive_int(name: str) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except ValueError:
        return None


CHECK_BATCH_MAX_ITEMS = _env_positive_int("GRAPE_AUTHZ_CHECK_BATCH_MAX_ITEMS")
# <undecided: 需要单页规模实测>；未配置时不设默认上限（None）。
LIST_DEFAULT_LIMIT = _env_positive_int("GRAPE_AUTHZ_LIST_LIMIT")


class CheckBatchRequest(BaseModel):
    items: list[CheckRequest] = Field(default_factory=list, max_length=CHECK_BATCH_MAX_ITEMS)


class SubjectUpsert(BaseModel):
    external_ref: str
    kind: str = "human"
    op: str = "upsert"          # upsert | enable | disable
    accountable: str = ""
    origin: str = "system"


class BundleUpsert(BaseModel):
    code: str
    org_id: str = ""
    selector: dict | None = None
    capabilities: list[str] | None = None


class BindingOp(BaseModel):
    op: str                     # grant | revoke | update
    subject: str
    bundle: str
    scope: str
    exclusions: list[str] | None = None
    valid_until: float | None = None
    org_id: str = ""
    granted_by: str = "system"


class OrgDefault(BaseModel):
    org_id: str
    mode: str                   # none | selected | all


# ---------------------------------------------------------------- 运维

@public.get("/health")
def health():
    try:
        body = db.health()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse(status_code=503,
                            content={"ok": False, "service": "authz", "error": str(exc)[:200]})
    body["contract_version"] = CONTRACT_VERSION
    return body


# ---------------------------------------------------------------- 判定

def _check(req: CheckRequest) -> dict:
    payload = req.model_dump()
    res = service.decide(payload)
    service.log_decision(payload, res)
    return {**res, "reason_zh": service.reason_label_zh(res.get("reason", "")),
            "contract_version": CONTRACT_VERSION}


@secure.post("/v1/check")
def check(req: CheckRequest):
    return _run(lambda: _check(req))


@secure.post("/v1/check_batch")
def check_batch(req: CheckBatchRequest):
    return _run(lambda: {
        "results": [_check(item) for item in req.items],
        "contract_version": CONTRACT_VERSION,
    })


# ---------------------------------------------------------------- 目录

@secure.get("/v1/capabilities")
def capabilities(domain: str = ""):
    return _run(lambda: {"items": service.list_capabilities(domain),
                         "contract_version": CONTRACT_VERSION})


class RegistrySync(BaseModel):
    module: str
    capabilities: list[dict] = Field(default_factory=list)


@secure.post("/v1/registry/sync")
def registry_sync(req: RegistrySync):
    return _run(lambda: {**service.registry_sync(req.module, req.capabilities),
                         "contract_version": CONTRACT_VERSION})


# ---------------------------------------------------------------- 主体

@secure.get("/v1/subjects")
def subjects(kind: str = "", q: str = "", limit: int | None = LIST_DEFAULT_LIMIT):
    return _run(lambda: {"items": service.list_subjects(kind, q, limit),
                         "contract_version": CONTRACT_VERSION})


@secure.post("/v1/subjects/upsert")
def subjects_upsert(req: SubjectUpsert):
    def run():
        if req.op == "disable":
            return {**service.set_subject_status(req.external_ref, "disabled"),
                    "contract_version": CONTRACT_VERSION}
        sid = service.upsert_subject(req.external_ref, req.kind, req.accountable, req.origin)
        if req.op == "enable":
            service.set_subject_status(req.external_ref, "active")
        return {"id": sid, "status": "active", "contract_version": CONTRACT_VERSION}

    return _run(run)


# ---------------------------------------------------------------- 包

@secure.get("/v1/roles")
def roles(org_id: str = ""):
    return _run(lambda: {"items": service.list_bundles(org_id),
                         "contract_version": CONTRACT_VERSION})


@secure.get("/v1/roles/{role_id}/capabilities")
def role_capabilities(role_id: str, org_id: str = ""):
    return _run(lambda: {**service.bundle_capability_details(role_id, org_id),
                         "contract_version": CONTRACT_VERSION})


@secure.put("/v1/roles/{role_id}")
def role_upsert(role_id: str, req: BundleUpsert):
    def run():
        if service.get_bundle(role_id, req.org_id):
            data = service.update_bundle(role_id, req.org_id, req.selector, req.capabilities)
        else:
            data = service.create_bundle(
                role_id, req.org_id, selector=req.selector, caps=req.capabilities, is_system=False,
            )
        return {**data, "contract_version": CONTRACT_VERSION}

    return _run(run)


@secure.delete("/v1/roles/{role_id}")
def role_delete(role_id: str, org_id: str = ""):
    return _run(lambda: {**service.delete_bundle(role_id, org_id),
                         "contract_version": CONTRACT_VERSION})


# ---------------------------------------------------------------- 绑定

@secure.get("/v1/bindings")
def bindings(scope_ref: str = "", subject_ref: str = "", limit: int | None = LIST_DEFAULT_LIMIT):
    return _run(lambda: {"items": service.list_bindings(scope_ref, subject_ref, limit),
                         "contract_version": CONTRACT_VERSION})


@secure.post("/v1/bindings")
def bindings_op(req: BindingOp):
    def run():
        if req.op == "revoke":
            operator_id = str(req.granted_by or "system")
            return {**service.revoke(req.subject, req.bundle, req.scope, org_id=req.org_id,
                                     operator_id=operator_id,
                                     operator_type="system" if operator_id == "system" else "user",
                                     operator_source="authz-service"),
                    "contract_version": CONTRACT_VERSION}
        return {**service.grant(
            req.subject, req.bundle, req.scope,
            exclusions=req.exclusions, org_id=req.org_id, granted_by=req.granted_by, valid_until=req.valid_until,
        ), "contract_version": CONTRACT_VERSION}

    return _run(run)


# ---------------------------------------------------------------- 默认档

@secure.get("/v1/org-default")
def org_default_get(org_id: str):
    return _run(lambda: {"org_id": org_id, "mode": service.org_default(org_id),
                         "contract_version": CONTRACT_VERSION})


@secure.put("/v1/org-default")
def org_default_put(req: OrgDefault):
    return _run(lambda: (service.set_org_default(req.org_id, req.mode), {
        "ok": True, "org_id": req.org_id, "mode": req.mode,
        "contract_version": CONTRACT_VERSION,
    })[1])


# ---------------------------------------------------------------- 解释

@secure.get("/v1/effective")
def effective(subject: str, capability: str, scope: str, actor: str = "",
              credential_kind: str = "jwt", tier: str = "write"):
    def run():
        body = service.effective(subject, capability, scope, actor, credential_kind, tier)
        return {**body, "reason_zh": service.reason_label_zh(body.get("reason", "")),
                "contract_version": CONTRACT_VERSION}

    return _run(run)


@secure.get("/v1/decisions")
def decisions(scope: str = "", reason: str = "", since: float = 0.0,
              limit: int | None = LIST_DEFAULT_LIMIT, subject_ref: str = ""):
    return _run(lambda: {"items": service.list_decisions(scope, reason, since, limit, subject_ref),
                         "contract_version": CONTRACT_VERSION})


# ---------------------------------------------------------------- 聚合

router = APIRouter()
router.include_router(public)
router.include_router(secure)