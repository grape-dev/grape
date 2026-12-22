"""LLM Broker 形态管理 API（阶段 1 P4，2026-12-09）。

- GET  /api/admin/llm-broker           当前形态 / 入口 URL / 版本 / secret 状态
- PUT  /api/admin/llm-broker           切换形态（off|embedded|external），落审计
- POST /api/admin/llm-broker/probe     打真实入口 /healthz（经域名 path，而非环回）

设计要点（spec §5.1/§5.2）：
- 唯一权威是 DB 单行表 `grape_t_llm_broker_settings`，签票链 5s 内感知；
- **永不回显 secret 值**，只回「已配置/未配置」布尔；
- 切换失败也要审计（记失败原因），不能只记成功——否则「谁在什么时候切坏
  的」这个问题永远查不出来；
- 探测走**对外入口**（broker_url），不是数据面环回：运维要验证的是
  「沙箱能不能打进来」，环回自测通过不代表链路通。
"""
from __future__ import annotations
from src.kernel.audit.decorators import audited

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from src.api.deps import require_admin
from src.kernel.config import log

router = APIRouter(prefix="/api/admin/llm-broker", tags=["llm-broker-admin"])

# 鉴权：管理台 JWT（role=admin，token_version 对 admin_accounts）。
# ⚠️ 不能用 `require_no_session_token`——那是**用户**体系（grape_accounts）的鉴权，
# 管理台 token 的 sub 是 admin_accounts.id，撞到用户表上会得到 ACCOUNT_DISABLED。
# 这个错误只有在真机首次登录时才会暴露：单测里 dependency 被 override，永远看不出。


class SettingsIn(BaseModel):
    mode: str
    broker_url: str = ""
    dataplane_path: "str | None" = None


class ProbeIn(BaseModel):
    """探测草稿：填了未保存的新配置时按草稿探（先验通再保存）。

    字段语义：None=调用方没带（回落已保存配置，兼容 API 老用法）；
    非空=草稿值；空串=**显式空着**——external 下拦住（「origin 未填」），
    与保存口径一致（保存时必填校验拦空串，探测也不该静默偷用旧 origin
    造成「不填也能探通→以为能保存」的假阳性）。
    """
    broker_url: "str | None" = None
    dataplane_path: "str | None" = None


def _secret_configured() -> bool:
    """config 轮换池或 env 任一已配置（只回布尔，绝不回显或比较 secret 值）。"""
    import os as _os
    from src.kernel.security_config import get_llm_broker_secret_keys
    if (get_llm_broker_secret_keys() or "").strip():
        return True
    return bool((_os.environ.get("GRAPE_LLM_TOKEN_SECRET") or "").strip())


@router.get("")
def get_llm_broker_settings(user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_settings as s
    cur = s.get_settings(force=True)
    return {
        "mode": cur.get("mode") or "",
        "broker_url": cur.get("broker_url") or "",
        "dataplane_path": cur.get("dataplane_path") or "",
        "updated_by": cur.get("updated_by") or "",
        "updated_at": cur.get("updated_at") or "",
        "version": cur.get("version") or 0,
        "missing_table": bool(cur.get("missing_table")),
        "missing_row": bool(cur.get("missing_row")),
        "secret_configured": _secret_configured(),
        "cache_ttl_seconds": s._CACHE_TTL,
    }


@router.put("")
@audited
def put_llm_broker_settings(body: SettingsIn, request: Request,
                             user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_settings as s
    from src.domains.mgmt.auth.audit import log_audit

    before = s.get_settings(force=True)
    actor = str(user.get("username") or user.get("id") or "")
    ip = ""
    try:
        ip = (request.client.host if request.client else "") or ""
    except Exception:
        ip = ""
    try:
        after = s.update_settings(body.mode, body.broker_url, actor,
                                    dataplane_path=body.dataplane_path)
    except ValueError as e:
        # 失败也审计：否则「谁把形态切成什么」只能看到成功的那几次
        log_audit("llm_broker_mode_change", operator_id=actor, ip=ip,
                  detail={"result": "rejected", "reason": str(e),
                          "requested_mode": body.mode,
                          "requested_url": body.broker_url,
                          "requested_path": body.dataplane_path,
                          "before": {"mode": before.get("mode"),
                                     "broker_url": before.get("broker_url"),
                                     "dataplane_path": before.get("dataplane_path")}})
        raise HTTPException(status_code=400, detail={"code": 400, "message": str(e)})
    log_audit("llm_broker_mode_change", operator_id=actor, ip=ip,
              detail={"result": "ok",
                      "before": {"mode": before.get("mode"),
                                 "broker_url": before.get("broker_url"),
                                 "dataplane_path": before.get("dataplane_path")},
                      "after": {"mode": after.get("mode"),
                                "broker_url": after.get("broker_url"),
                                "dataplane_path": after.get("dataplane_path")},
                      "version": after.get("version")})
    log.info(f"llm-broker mode changed by {actor}: "
             f"{before.get('mode')} -> {after.get('mode')} url={after.get('broker_url')}")
    return {"ok": True, "settings": after}


@router.post("/probe")
@audited
def probe_llm_broker(body: "ProbeIn | None" = None,
                     user: dict = Depends(require_admin)):
    """打对外入口的 /healthz —— 验的是沙箱视角，不是本机环回。

    URL 拼接与签票链同源：origin（broker_url）+ 当前数据面前缀——前缀单一
    来源，探测始终打数据面真实入口。曾只拼 broker_url+"/healthz"：origin 化
    后变成探主控自己的 healthz，200 恒绿、数据面死了也看不出来（假阳性）。

    body 可带草稿（broker_url/dataplane_path）：填了新配置还没保存时按草稿探
    ——先验通再保存，避免「保存后才发线不通」把坏配置写进生效行。不带 body
    或字段为空时探已保存配置（旧行为）。
    """
    import httpx
    from src.domains.runtime import llm_broker_settings as s

    cur = s.get_settings(force=True)
    origin = (cur.get("broker_url") or "").rstrip("/")
    prefix = s.resolve_dataplane_path(cur)
    if body is not None:
        if body.broker_url is None:
            pass  # 没带字段：回落已保存 origin（兼容老调用）
        else:
            draft_origin = body.broker_url.strip().rstrip("/")
            if not draft_origin:
                # 显式空着（表单清空了 origin）——与保存口径一致地拦住
                return {"ok": False, "reason": "broker_url draft is empty — fill "
                        "the origin before probing (empty would save-fail too)",
                        "mode": cur.get("mode")}
            origin = draft_origin
        if body.dataplane_path is None:
            pass  # 没带字段：沿用已保存前缀
        elif body.dataplane_path.strip():
            try:
                path = s.validate_dataplane_path(body.dataplane_path)
            except ValueError:
                return {"ok": False, "reason": "invalid dataplane_path draft "
                        "(must look like /llm-gw)", "mode": cur.get("mode")}
            prefix = path
        else:
            prefix = s.DEFAULT_PATH  # 空串草稿 = 显式清空回落默认
    if not origin:
        return {"ok": False, "reason": "broker_url not configured", "mode": cur.get("mode")}
    url = f"{origin}{prefix}/healthz"
    try:
        r = httpx.get(url, timeout=5.0)  # <undecided: 需探测目标 healthz p95>（单跳健康检查，5s 宽容上限）
        # 只认数据面 healthz 的契约体 {"ok": true}——nginx 未铺该前缀时请求
        # 落 SPA 兜底 location，回登录页 HTML + 200；按状态码判会把这种
        # 「前缀没配」当「探测通过」（实测 /llm-gw-py 即假绿）。
        resp_body = {}
        try:
            resp_body = r.json()
        except Exception:
            resp_body = {}
        ok = r.status_code == 200 and resp_body.get("ok") is True
        reason = "" if ok else (
            "dataplane healthz not reached (HTTP %s, %s)" % (
                r.status_code, "non-JSON body (nginx fallback?)" if not resp_body else "body missing ok")
        ) if r.status_code == 200 else f"HTTP {r.status_code}"
        return {"ok": ok, "status": r.status_code, "url": url,
                "reason": reason, "mode": cur.get("mode")}
    except Exception as e:
        return {"ok": False, "reason": str(e), "url": url, "mode": cur.get("mode")}