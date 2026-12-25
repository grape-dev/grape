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
    # DB 追加白名单（spec §C4.5）：JSON 数组 ["GET xxx", ...]；None=未提交保留，
    # ""=清空回落代码底座。管理面/写方法在 settings 层校验即拒（400）。
    allowed_endpoints: "str | None" = None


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
    """通道鉴权就绪状态（只回布尔，绝不回显或比较凭据值）。

    ctr1 票退役后：embedded/off 无通道鉴权需求=就绪；external 需至少一个
    enabled 节点凭据（管理台「新建节点」登记），否则数据面无法调控制面。
    """
    try:
        from src.domains.runtime import llm_broker_settings as _s
        mode = str((_s.get_settings(force=True) or {}).get("mode") or "")
    except Exception:
        mode = ""
    if mode != "external":
        return True
    try:
        from src.domains.runtime import llm_broker_nodes as _nodes
        return _nodes.has_ready_node()
    except Exception:
        return False


def _node_readiness() -> dict:
    """节点就绪度摘要（签票闸门提示用）：total/ready/pending；失败只降级为 0。"""
    try:
        from src.domains.runtime import llm_broker_nodes as _nodes
        return _nodes.node_readiness_counts()
    except Exception:
        return {"total": 0, "ready": 0, "pending": 0}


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
        "node_readiness": _node_readiness(),
        "allowed_endpoints": cur.get("allowed_endpoints", ""),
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
                                  dataplane_path=body.dataplane_path,
                                  allowed_endpoints=body.allowed_endpoints)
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
        # 只认数据面 healthz 的契约体 {"ok":true,"name":"llm-proxy"}——nginx 未铺该前缀时请求
        # 落 SPA 兜底 location，回登录页 HTML + 200；按状态码判会把这种
        # 「前缀没配」当「探测通过」（实测 /llm-gw-py 即假绿）。name 校验再
        # 拦一道：前缀误指到其它同样回 {"ok":true} 的服务也判 fail。
        resp_body = {}
        try:
            resp_body = r.json()
        except Exception:
            resp_body = {}
        ok = r.status_code == 200 and resp_body.get("ok") is True \
            and resp_body.get("name") == "llm-proxy"
        reason = "" if ok else (
            "dataplane healthz not reached (HTTP %s, %s)" % (
                r.status_code,
                "non-JSON body (nginx fallback?)" if not resp_body
                else "body not llm-proxy healthz contract")
        ) if r.status_code == 200 else f"HTTP {r.status_code}"
        return {"ok": ok, "status": r.status_code, "url": url,
                "reason": reason, "mode": cur.get("mode")}
    except Exception as e:
        return {"ok": False, "reason": str(e), "url": url, "mode": cur.get("mode")}

# ===== 节点管理（random-token spec §C2/C3/C2.1）=====
# 每台 external 数据面 proxy 一张门禁卡：签发 show-once、吊销单机即时、
# 指纹 mismatch 需管理员显式确认。列表=被动落库事实（secret 永不回显）。

from pydantic import Field  # noqa: E402


class NodeCreateIn(BaseModel):
    # 边界来源：运维约定——node_id 是管理员起的主机标识，2/64 覆盖 hostname 惯例长度
    # （RFC 1123 主机名 1..63，留 1 位余量给副本后缀），过短无区分度、过长难审计。
    node_id: str = Field(min_length=2, max_length=64)
    group_label: str = ""
    fp_sha256: str = ""        # 机器指纹 sha256（/etc/machine-id 哈希）；可留空=首次来访自动采集候选（管理台采纳后绑定）
    fp_exempt: bool = False    # 容器等无稳定指纹环境
    note: str = ""


class NodeFpBindIn(BaseModel):
    # 下界来源：标准——SHA-256 截断摘要最小 16 hex（64bit）可定位；完整 64 hex 常态
    fp_sha256: str = Field(min_length=16)


class NodeOpIn(BaseModel):
    actor_note: str = ""


def _node_op_audit(user: dict, request: Request, action: str, node_id: str,
                   result: str, detail: dict | None = None) -> None:
    """节点凭据写操作统一审计（C3：谁/何时/对哪个 node；secret 永不入审计）。"""
    from src.domains.mgmt.auth.audit import log_audit
    actor = str(user.get("username") or user.get("id") or "?")
    ip = ""
    try:
        ip = (request.client.host if request.client else "") or ""
    except Exception:
        ip = ""
    log_audit(f"llm_broker_node_{action}", operator_id=actor, ip=ip,
              detail={"result": result, "node_id": node_id, **(detail or {})})


@router.get("/nodes")
def list_nodes(user: dict = Depends(require_admin)):
    """节点列表（§C2.1）：全部被动落库事实；secret 永不出现。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    rows = nodes.list_nodes()
    for row in rows:
        row["online"] = bool(nodes.is_node_online(row.get("last_seen_at")))
        row["ready"] = bool(nodes.is_node_ready(row))
    # 异常计数（近端审计聚合）：401/403/fingerprint_mismatch —— 查询失败只降级为空
    counts: dict = {}
    try:
        from src.domains.insight.public import broker_node_alert_counts
        counts = broker_node_alert_counts()
    except Exception:
        counts = {}
    return {"ok": True, "nodes": rows, "alert_counts": counts}


@router.post("/nodes")
@audited
def create_node(body: NodeCreateIn, request: Request,
                user: dict = Depends(require_admin)):
    """签发节点凭据（show-once）：secret 仅本次响应出现一次。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    try:
        node_id, secret = nodes.create_node(
            body.node_id.strip(), body.group_label.strip(), body.fp_sha256.strip(),
            body.fp_exempt, body.note)
    except ValueError as e:
        _node_op_audit(user, request, "create", body.node_id, "rejected",
                       {"reason": str(e)})
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.error(f"llm-broker node create failed id={body.node_id}: {e}")
        _node_op_audit(user, request, "create", body.node_id, "error")
        raise HTTPException(status_code=502, detail="node create failed (db)")
    _node_op_audit(user, request, "create", node_id, "ok",
                   {"group_label": body.group_label.strip()})
    return {"ok": True, "node_id": node_id,
            "secret": secret,  # ⚠️ show-once：仅此一次，库里只有 sha256
            "hint": "store in /etc/grape/llm_broker.env (chmod 600) on the proxy host; "
                    "it cannot be retrieved again"}


@router.post("/nodes/{node_id}/rotate")
@audited
def rotate_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    """轮换：签新 secret 换旧 hash（旧凭据即刻失效；指纹/分组保留）。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    out = nodes.rotate_node(node_id, str(user.get("username") or user.get("id") or "?"))
    if not out:
        _node_op_audit(user, request, "rotate", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "rotate", node_id, "ok")
    return {"ok": True, "node_id": out[0], "secret": out[1],
            "hint": "show-once; update proxy host env and restart"}


@router.post("/nodes/{node_id}/revoke")
@audited
def revoke_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    """吊销（即时、单机）。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.set_enabled(node_id, False, actor):
        _node_op_audit(user, request, "revoke", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "revoke", node_id, "ok", {"enabled": False})
    return {"ok": True, "node_id": node_id, "enabled": False}


@router.post("/nodes/{node_id}/enable")
@audited
def enable_node(node_id: str, body: NodeOpIn, request: Request,
                user: dict = Depends(require_admin)):
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.set_enabled(node_id, True, actor):
        _node_op_audit(user, request, "enable", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "enable", node_id, "ok", {"enabled": True})
    return {"ok": True, "node_id": node_id, "enabled": True}


@router.post("/nodes/{node_id}/bind-fingerprint")
@audited
def bind_fingerprint(node_id: str, body: NodeFpBindIn, request: Request,
                     user: dict = Depends(require_admin)):
    """指纹 mismatch 确认绑定（管理员核对新指纹/来源 IP 后的动作；旧的作废）。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.bind_fingerprint(node_id, body.fp_sha256.strip(), actor):
        _node_op_audit(user, request, "bind_fingerprint", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "bind_fingerprint", node_id, "ok",
                   {"fp_sha256": body.fp_sha256.strip()})
    return {"ok": True, "node_id": node_id}


@router.post("/nodes/{node_id}/fp-exempt")
@audited
def mark_fp_exempt(node_id: str, body: NodeOpIn, request: Request,
                   user: dict = Depends(require_admin)):
    """标记无稳定指纹环境（容器）：跳过指纹校验，凭据仍鉴权。"""
    from src.domains.runtime import llm_broker_nodes as nodes
    actor = str(user.get("username") or user.get("id") or "?")
    if not nodes.mark_fp_exempt(node_id, actor):
        _node_op_audit(user, request, "fp_exempt", node_id, "not_found")
        raise HTTPException(status_code=404, detail=f"node {node_id} not found")
    _node_op_audit(user, request, "fp_exempt", node_id, "ok")
    return {"ok": True, "node_id": node_id, "fp_exempt": True}
