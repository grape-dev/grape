"""authz 域 · 判定内核（模型 v3：授予并集 → 三轴收窄 → 结论）。

对应 `permission-model-v2.md`：
- 授予 = 绑定并集 ∪ 组织默认档 ∪ 系统授予；
- 无 deny：错配靠改角色/撤销，紧急止损靠主体禁用（2026-12-07 决策）；
- 收窄三轴：范围 → 档位（mutating）→ 凭据类型（requires_credential）；
- 有效结果 = allow + reason + matched；
- auth 不持有时间维度（凭据过期、任务终态归认证侧）。

本模块只做数据与判定，不做 HTTP（见 routes.py）。
"""

from __future__ import annotations

import fnmatch
import json
import os
import time
import uuid
from typing import Any

from src.domains.authz import db

# 五域闭集
SCOPE_DOMAINS = ("platform", "org", "repo", "self", "global")

# reason 码（与模型文档保持一致）
ALLOW = "ALLOW"
UNKNOWN_CAPABILITY = "UNKNOWN_CAPABILITY"
CAPABILITY_RETIRED = "CAPABILITY_RETIRED"
SCOPE_INVALID = "SCOPE_INVALID"
NOT_MEMBER = "NOT_MEMBER"
SELF_SCOPE_DENIED = "SELF_SCOPE_DENIED"



ORG_DEFAULT_NONE = "ORG_DEFAULT_NONE"
TIER_INSUFFICIENT = "TIER_INSUFFICIENT"
CREDENTIAL_NARROWED = "CREDENTIAL_NARROWED"
SCOPE_OUT_OF_CREDENTIAL = "SCOPE_OUT_OF_CREDENTIAL"
CREDENTIAL_KIND_NOT_ALLOWED = "CREDENTIAL_KIND_NOT_ALLOWED"
ACTOR_MISSING = "ACTOR_MISSING"
SUBJECT_DISABLED = "SUBJECT_DISABLED"

# 中文文案（配置页/解释页一律用中文；能力码只作副标题或 tooltip）
REASON_LABELS_ZH: dict[str, str] = {
    ALLOW: "允许",
    UNKNOWN_CAPABILITY: "未知能力（未登记）",
    CAPABILITY_RETIRED: "能力已下线",
    SCOPE_INVALID: "作用域非法",
    NOT_MEMBER: "不是组织成员",
    SELF_SCOPE_DENIED: "只能操作本人",


    ORG_DEFAULT_NONE: "组织默认档未授权",
    TIER_INSUFFICIENT: "权限档位不足",
    CREDENTIAL_NARROWED: "凭据档位受限",
    SCOPE_OUT_OF_CREDENTIAL: "超出凭据允许范围",
    CREDENTIAL_KIND_NOT_ALLOWED: "凭据类型不允许",
    ACTOR_MISSING: "缺少发起人",
    SUBJECT_DISABLED: "主体已停用",
}

CAP_LABELS_ZH: dict[str, str] = {
    "repo.code.read": "读取代码",
    "repo.code.push": "推送代码",
    "repo.code.delete": "删除代码或分支",
    "repo.issue.read": "查看 Issue",
    "repo.issue.create": "创建 Issue",
    "repo.issue.write": "编辑 Issue",
    "repo.issue.close": "关闭 Issue",
    "repo.issue.update": "编辑 Issue",
    "repo.comment.read": "查看评论",
    "repo.comment.update": "编辑评论",
    "repo.pull_request.update": "编辑 PR",
    "repo.task.read": "查看任务",
    "repo.task.cancel": "取消任务",
    "repo.settings.write": "修改仓库设置",
    "repo.issue.delete": "删除 Issue",
    "repo.comment.create": "发表评论",
    "repo.comment.write": "编辑评论",
    "repo.comment.delete": "删除评论",
    "repo.pull_request.read": "查看 PR",
    "repo.pull_request.create": "创建 PR",
    "repo.pull_request.merge": "合并 PR",
    "repo.pull_request.delete": "删除 PR",
    "repo.settings.read": "查看仓库设置",
    "repo.settings.delete": "删除仓库设置",
    "repo.label.write": "管理标签",
    "repo.milestone.write": "管理里程碑",
    "repo.artifact.delete": "清理构建产物",
    "org.member.read": "查看组织成员",
    "org.member.grant": "添加或邀请成员",
    "org.member.create": "添加组织成员",
    "org.member.update": "修改成员角色",
    "org.member.delete": "移除组织成员",
    "org.member.remove": "移除组织成员",
    "org.role.read": "查看组织角色",
    "org.role.grant": "授予组织角色",
    "org.settings.write": "修改组织设置",
    "org.settings.delete": "删除组织",
    "org.repo.create": "在组织下建仓",
    "org.repo.update": "修改组织仓库配置",
    "org.repo.delete": "移除组织仓库",
    "org.repo.transfer": "转移组织仓库",
    "org.audit.read": "查看组织审计",
    "platform.user.read": "查看平台用户",
    "platform.user.write": "管理平台用户",
    "platform.config.write": "修改平台配置",
    "platform.audit.read": "查看平台审计",
    "platform.patrol.invoke": "触发平台巡检",
    "self.credential.read": "查看我的凭据",
    "self.credential.write": "修改我的凭据",
    "self.credential.delete": "删除我的凭据",
    "self.password.write": "修改我的密码",
    "self.notification.write": "修改我的通知设置",
    "global.skill.read": "使用共享技能",
    "repo.scene.read": "查看项目场景",
    "repo.scene.create": "创建项目场景",
    "repo.scene.update": "修改项目场景",
    "repo.scene.delete": "删除项目场景",
    "repo.scene.copy": "复制项目场景",
    "repo.scene.apply": "应用场景到仓库",
    "repo.scene.reveal": "查看场景密钥字段",
    "repo.pipeline.read": "查看流水线",
    "repo.autopilot.read": "查看自动化任务",
    "repo.autopilot.create": "创建自动化任务",
    "repo.autopilot.update": "修改自动化任务",
    "repo.autopilot.delete": "删除自动化任务",
    "repo.autopilot.trigger": "触发自动化任务",
    "repo.autopilot.subscribe": "订阅自动化任务",
    "repo.knowledge.read": "查看项目知识库",
    "repo.knowledge.create": "新增知识条目",
    "repo.knowledge.update": "修改知识条目",
    "repo.knowledge.delete": "删除知识条目",
    "platform.scene_market.read": "查看场景市场",
    "platform.scene_market.write": "管理场景市场",
    "self.im.read": "查看 IM 渠道",
    "self.im.write": "管理 IM 渠道",
    "self.runtime.read": "查看 Agent 运行时",
    "self.runtime.write": "管理 Agent 运行时",
    "org.observability.read": "查看运行驾驶舱",
}

BUNDLE_LABELS_ZH: dict[str, str] = {
    "personal-owner": "个人空间所有者",
    "repo-viewer": "浏览者（只读）",
    "repo-developer": "开发者（内容写入）",
    "repo-maintainer": "维护者（内容治理）",
    "repo-admin": "仓库管理员（全部）",

    "org-owner": "组织所有者",
    "org-admin": "组织管理员",
    "org-member": "组织成员",
    "platform-admin": "平台管理员",
    "platform-operator": "平台运营",
    "platform-auditor": "平台审计",
}


CAP_CATEGORY_ZH: dict[str, str] = {
    "issue": "需求中心",
    "pull_request": "评审中心",
    "code": "代码中心",
    "comment": "评论互动",
    "task": "流水线",
    "scene": "场景中心",
    "artifact": "产物",
    "settings": "仓库设置",
    "member": "组织与成员",
    "role": "组织与成员",
    "info": "组织与成员",
    "repo": "仓库管理",
    "knowledge": "知识库",
    "context": "上下文",
    "scene_market": "场景市场",
    "pipeline": "流水线",
    "autopilot": "自动化",
    "im": "IM 渠道",
    "runtime": "设备中心",
    "observability": "可观测性",
    "audit": "审计",
    "dispatch": "跨仓调度",
    "credential": "平台凭据",
    "provision": "provision",
    "bundle": "权限角色",
    "capability": "权限目录",
}


def cap_label_zh(code: str) -> str:
    if code in CAP_LABELS_ZH:
        return CAP_LABELS_ZH[code]
    parts = str(code).split(".")
    if len(parts) == 3:
        domain, resource, action = parts
        return f"{DOMAIN_ZH.get(domain, domain)}·{RESOURCE_ZH.get(resource, resource)}·{ACTION_ZH.get(action, action)}"
    return str(code)


DOMAIN_ZH = {
    "platform": "平台", "org": "组织", "repo": "仓库", "self": "个人", "global": "共享",
}
RESOURCE_ZH = {
    "code": "代码", "issue": "Issue", "pull_request": "PR", "comment": "评论",
    "settings": "设置", "member": "成员", "role": "角色", "repo": "仓库",
    "audit": "审计", "config": "配置", "patrol": "巡检", "credential": "凭据",
    "password": "密码", "notification": "通知", "skill": "技能",
    "label": "标签", "milestone": "里程碑", "artifact": "产物", "user": "用户",
}
ACTION_ZH = {
    "read": "查看", "list": "列出", "create": "创建", "write": "修改",
    "delete": "删除", "push": "推送", "review": "评审", "merge": "合并",
    "invoke": "调用", "grant": "授予", "revoke": "撤销",
}


def reason_label_zh(reason: str) -> str:
    return REASON_LABELS_ZH.get(reason, reason)


def now() -> float:
    import time

    return time.time()


def _new_id() -> str:
    return str(uuid.uuid4())


def _json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return []
    return [str(x) for x in value] if isinstance(value, list) else []


def _parse_scope(scope_ref: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in (scope_ref or "").split("/"):
        if ":" in seg:
            k, v = seg.split(":", 1)
            out[k] = v
    return out


def scope_domain(scope_ref: str) -> str:
    if scope_ref == "platform":
        return "platform"
    if scope_ref == "global":
        return "global"
    if scope_ref == "self":
        return "self"
    parts = _parse_scope(scope_ref)
    if parts.get("org") and parts.get("repo"):
        return "repo"
    if parts.get("org"):
        return "org"
    return ""


# ------------------------------------------------------------------ 读取

def get_subject(ref: str) -> dict | None:
    if not ref:
        return None
    row = db.conn().execute("SELECT * FROM grape_t_auth_subject WHERE id=?", (ref,)).fetchone()
    if row:
        return dict(row)
    row = db.conn().execute(
        "SELECT * FROM grape_t_auth_subject WHERE external_ref=?", (ref,)
    ).fetchone()
    return dict(row) if row else None


def get_capability(code: str) -> dict | None:
    row = db.conn().execute("SELECT * FROM grape_t_auth_capability WHERE code=?", (code,)).fetchone()
    return dict(row) if row else None


def get_bundle(code: str, org_id: str = "") -> dict | None:
    row = db.conn().execute(
        "SELECT * FROM grape_t_auth_bundle WHERE code=? AND org_id=?", (code, org_id)
    ).fetchone()
    return dict(row) if row else None


def binding_version() -> int:
    row = db.conn().execute("SELECT v FROM grape_t_auth_meta WHERE k='binding_version'").fetchone()
    return int(row["v"]) if row else 1


def _bump() -> None:
    c = db.conn()
    cur = c.execute("SELECT v FROM grape_t_auth_meta WHERE k='binding_version'").fetchone()
    if cur:
        c.execute("UPDATE grape_t_auth_meta SET v=? WHERE k='binding_version'", (str(int(cur["v"]) + 1),))
    else:
        c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES('binding_version','1')")
    c.commit()


# ------------------------------------------------------------------ 写入

def _audit_change(event_type: str, detail: dict) -> None:
    """认证/授权写入审计；失败只告警，不回滚已提交的权限变更。"""
    try:
        from src.domains.mgmt.auth.audit import log_audit
        payload = dict(detail)
        raw_operator_id = str(payload.get("operator_id") or "").strip()
        operator_type = str(payload.get("operator_type") or "").strip()
        if not raw_operator_id and not operator_type:
            # 未显式提供操作者字段：保持基线语义（operator 记 system，detail 不追加字段）。
            log_audit(event_type, operator_id="system", detail=payload)
            return
        operator_id = raw_operator_id or "unknown"
        payload["operator_id"] = operator_id
        if operator_type:
            payload["operator_type"] = operator_type
            operator_source = str(payload.get("operator_source") or "").strip()
            if operator_source:
                payload["operator_source"] = operator_source
            user_id = 0 if operator_type == "system" else operator_id
            log_audit(event_type, user_id=user_id, operator_id=operator_id,
                      operator_type=operator_type, detail=payload)
            return
        log_audit(event_type, operator_id=operator_id, detail=payload)
    except Exception as exc:  # noqa: BLE001
        from src.kernel.config import log
        log.warning(f"authz audit failed event={event_type}: {exc}")

def upsert_subject(external_ref: str, kind: str = "human", accountable: str = "",
                   origin: str = "system") -> str:
    c = db.conn()
    row = c.execute("SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (external_ref,)).fetchone()
    if row:
        return row["id"]
    sid = _new_id()
    c.execute(
        "INSERT INTO grape_t_auth_subject(id,kind,external_ref,status,accountable,origin)"
        " VALUES(?,?,?,'active',?,?)",
        (sid, kind, external_ref, accountable, origin),
    )
    c.commit()
    _audit_change("authz_subject_created", {"subject": external_ref, "kind": kind, "origin": origin})
    return sid


def create_bundle(code: str, org_id: str = "", selector: dict | None = None,
                  caps: list[str] | None = None, is_system: bool = False) -> dict:
    c = db.conn()
    row = c.execute(
        "SELECT id FROM grape_t_auth_bundle WHERE code=? AND org_id=?", (code, org_id)
    ).fetchone()
    if row:
        return {"id": row["id"], "idempotent": True}
    if selector is not None:
        _validate_selector(selector)
    bid = _new_id()
    c.execute(
        "INSERT INTO grape_t_auth_bundle(id,code,selector,version,is_system,org_id)"
        " VALUES(?,?,?,1,?,?)",
        (bid, code, json.dumps(selector, ensure_ascii=False) if selector else None,
         1 if is_system else 0, org_id),
    )
    for cap in sorted(set(caps or [])):
        if not get_capability(cap):
            raise ValueError(f"UNKNOWN_CAPABILITY: {cap}")
        c.execute(
            "INSERT INTO grape_t_auth_bundle_capability(bundle_id,capability_code) VALUES(?,?)",
            (bid, cap),
        )
    c.commit()
    _audit_change("authz_bundle_created", {"code": code, "org_id": org_id, "is_system": bool(is_system), "caps": sorted(caps or [])})
    return {"id": bid, "idempotent": False, "version": 1}


def _validate_selector(selector: dict) -> None:
    if not isinstance(selector, dict):
        raise ValueError("SELECTOR_INVALID")
    if not (selector.get("actions") or selector.get("capabilities")):
        raise ValueError("SELECTOR_EMPTY")
    if selector.get("mutating") not in (None, 0, 1):
        raise ValueError("SELECTOR_MUTATING_INVALID")


# <undecided: 需要能力目录变更频率与陈旧容忍度测量>；目录写入时会主动失效。
# 未显式配置 GRAPE_AUTHZ_CAPABILITY_CATALOG_TTL 时不启用缓存（每次查库）。
def _capability_catalog_ttl_seconds() -> float | None:
    raw = os.environ.get("GRAPE_AUTHZ_CAPABILITY_CATALOG_TTL", "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
        return value if value > 0 else None
    except ValueError:
        return None


_CAPABILITY_CATALOG_TTL_SECONDS = _capability_catalog_ttl_seconds()
_capability_catalog_cache: dict[str, Any] = {"conn": None, "ts": 0.0, "map": None}


def _invalidate_capability_catalog() -> None:
    _capability_catalog_cache["conn"] = None
    _capability_catalog_cache["ts"] = 0.0
    _capability_catalog_cache["map"] = None


def _capability_catalog() -> dict[str, dict]:
    """一次取回能力目录，短 TTL 缓存；目录写入时主动失效。"""
    conn = db.conn()
    cached = _capability_catalog_cache
    if (_CAPABILITY_CATALOG_TTL_SECONDS is not None
            and cached["map"] is not None and cached["conn"] is conn
            and time.monotonic() - cached["ts"] < _CAPABILITY_CATALOG_TTL_SECONDS):
        return cached["map"]
    rows = conn.execute("SELECT * FROM grape_t_auth_capability").fetchall()
    cap_map = {str(r["code"]): dict(r) for r in rows}
    cached.update({"conn": conn, "ts": time.monotonic(), "map": cap_map})
    return cap_map


def expand_selector(selector: dict, cap_map: dict[str, dict] | None = None) -> set[str]:
    rows = list((cap_map if cap_map is not None else _capability_catalog()).values())
    explicit = selector.get("capabilities")
    if explicit is not None:
        out = {str(x) for x in explicit if str(x)}
    else:
        pats = [str(x) for x in (selector.get("actions") or [])]
        out = {
            r["code"]
            for r in rows
            if (r["lifecycle"] or "active") == "active"
            and any(fnmatch.fnmatchcase(r["code"], p) for p in pats)
        }
    if selector.get("mutating") is not None:
        keep = {r["code"] for r in rows if int(r["mutating"]) == int(selector["mutating"])}
        out &= keep
    excludes = [str(x) for x in (selector.get("exclude") or [])]
    if excludes:
        out = {code for code in out if not any(fnmatch.fnmatchcase(code, p) for p in excludes)}
    return out


def bundle_caps(bundle: dict, cap_map: dict[str, dict] | None = None) -> set[str]:
    sel = bundle.get("selector")
    if sel:
        return expand_selector(json.loads(sel), cap_map)
    rows = db.conn().execute(
        "SELECT capability_code FROM grape_t_auth_bundle_capability WHERE bundle_id=?",
        (bundle["id"],),
    ).fetchall()
    return {r["capability_code"] for r in rows}


_OWNER_BUNDLES = {"org-owner", "personal-owner"}


def _is_owner_bundle(bundle: dict | None) -> bool:
    return bool(bundle and str(bundle.get("code") or "") in _OWNER_BUNDLES)


def grant(subject_ref: str, bundle_code: str, scope_ref: str, *,
          exclusions: list[str] | None = None, granted_by: str = "system",
          org_id: str = "", valid_until: float | None = None,
          layer: str = "") -> dict:
    """授包：主体 × 包 × scope + 减项；同三元组仅一条 active（幂等）。"""
    subject = get_subject(subject_ref)
    if not subject:
        raise ValueError(f"UNKNOWN_SUBJECT: {subject_ref}")
    if not org_id and scope_ref.startswith("org:"):
        org_id = scope_ref.split("/repo:", 1)[0][4:]
    bundle = get_bundle(bundle_code, org_id) or get_bundle(bundle_code, "")
    if not bundle:
        raise ValueError(f"UNKNOWN_BUNDLE: {bundle_code}")
    if _is_owner_bundle(bundle):
        _gb = str(granted_by or "")
        if _gb and _gb != "system":
            for _k in ("external_ref", "id"):
                _sid = str(subject.get(_k) or "")
                if _sid and (_sid == _gb or _sid.endswith(":" + _gb)):
                    raise ValueError("SELF_ESCALATION_DENIED")
    if scope_ref.startswith("self"):
        raise ValueError("SCOPE_INVALID: self 域不接受绑定")
    domain = scope_domain(scope_ref)
    if domain not in ("platform", "org", "repo", "global"):
        raise ValueError(f"SCOPE_INVALID: {scope_ref}")
    layer = layer or _scope_layer(scope_ref)

    caps = bundle_caps(bundle)
    # 组织包含其仓库：org 作用域绑定可携带 repo 域能力（成员只读位即按此授权）。
    # 反向不成立——repo 作用域只承载 repo 域能力，免得组织能力借仓库作用域外溢。
    ok_domains = (domain, "repo") if domain == "org" else (domain,)
    for code in caps:
        cap = get_capability(code)
        if not cap or cap["domain"] not in ok_domains:
            raise ValueError(f"CAPABILITY_DOMAIN_MISMATCH: {code} != {domain}")

    excl = sorted({str(x) for x in (exclusions or []) if str(x)})
    bad = [x for x in excl if x not in caps]
    if bad:
        raise ValueError(f"EXCLUSION_NOT_IN_BUNDLE: {','.join(bad[:5])}")

    c = db.conn()
    cur = c.execute(
        "SELECT id, exclusions FROM grape_t_auth_binding"
        " WHERE subject_id=? AND bundle_id=? AND scope_ref=? AND status='active'",
        (subject["id"], bundle["id"], scope_ref),
    ).fetchone()
    if cur:
        if _json_list(cur["exclusions"]) != excl:
            snapshot = sorted(caps - set(excl))
            c.execute(
                "UPDATE grape_t_auth_binding SET exclusions=?, caps_snapshot=?, template_version=?"
                " WHERE id=?",
                (json.dumps(excl, ensure_ascii=False),
                 json.dumps(snapshot, ensure_ascii=False),
                 int(bundle["version"]), cur["id"]),
            )
            _bump()
        return {"id": cur["id"], "idempotent": True}

    snapshot = sorted(caps - set(excl))
    bid = _new_id()
    c.execute(
        "INSERT INTO grape_t_auth_binding(id,subject_id,bundle_id,scope_ref,exclusions,"
        " template_version,caps_snapshot,granted_by,status,valid_from,valid_until,active_flag,layer)"
        " VALUES(?,?,?,?,?,?,?,?,'active',?,?,1,?)",
        (bid, subject["id"], bundle["id"], scope_ref,
         json.dumps(excl, ensure_ascii=False), int(bundle["version"]),
         json.dumps(snapshot, ensure_ascii=False), granted_by, now(), valid_until, layer),
    )
    _bump()
    _audit_change("authz_grant", {"subject": subject_ref, "bundle": bundle_code, "scope": scope_ref,
                                   "org_id": org_id, "granted_by": granted_by, "operator_id": granted_by})
    return {"id": bid, "idempotent": False, "template_version": int(bundle["version"])}


def operator_identity(operator_id: str = "", operator_source: str = "api") -> dict:
    value = str(operator_id or "").strip() or "system"
    return {
        "operator_id": value,
        "operator_type": "system" if value == "system" else "user",
        "operator_source": str(operator_source or "").strip() or "api",
    }


def revoke(subject_ref: str, bundle_code: str, scope_ref: str, *, org_id: str = "",
           operator_id: str = "", operator_type: str = "user",
           operator_source: str = "api") -> dict:
    subject = get_subject(subject_ref)
    if not org_id and scope_ref.startswith("org:"):
        org_id = scope_ref.split("/repo:", 1)[0][4:]
    bundle = get_bundle(bundle_code, org_id) or get_bundle(bundle_code, "")
    if not subject or not bundle:
        return {"revoked": 0}
    c = db.conn()
    cur = c.execute(
        "SELECT id FROM grape_t_auth_binding WHERE subject_id=? AND bundle_id=?"
        " AND scope_ref=? AND status='active'",
        (subject["id"], bundle["id"], scope_ref),
    ).fetchone()
    if not cur:
        return {"revoked": 0}
    if _is_owner_bundle(bundle) and "/repo:" not in scope_ref:
        target_kind = str(subject.get("kind") or "")
        if (str(bundle.get("code") or "") == "personal-owner"
                and str(scope_ref).startswith("org:") and target_kind == "human"):
            raise ValueError("PERSONAL_OWNER_PROTECTED")
        row = c.execute(
            "SELECT COUNT(*) AS n FROM grape_t_auth_binding b"
            " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
            " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
            " WHERE b.scope_ref=? AND b.status='active'"
            " AND s.kind='human'"
            " AND u.code IN ('org-owner','personal-owner')",
            (scope_ref,),
        ).fetchone()
        human_owners = int((dict(row).get("n") if row else 0) or 0)
        remaining = human_owners - (1 if target_kind == "human" else 0)
        if remaining < 1:
            raise ValueError("LAST_OWNER_PROTECTED")
    t = now()
    c.execute(
        "UPDATE grape_t_auth_binding SET status='revoked', revoked_at=?, valid_until=?, active_flag=NULL"
        " WHERE id=?",
        (t, t, cur["id"]),
    )
    _bump()
    operator_id = str(operator_id or "").strip()
    if not operator_id:
        from src.kernel.config import log
        log.warning(
            f"[AUTHZ] revoke missing operator_id subject={subject_ref} bundle={bundle_code} "
            f"scope={scope_ref}; recording unknown")
        operator_id = "unknown"
    operator_type = "system" if operator_id == "system" else (str(operator_type or "").strip() or "user")
    operator_source = str(operator_source or "").strip() or "api"
    _audit_change("authz_revoke", {"subject": subject_ref, "bundle": bundle_code, "scope": scope_ref,
                                   "org_id": org_id, "operator_id": operator_id,
                                   "operator_type": operator_type, "operator_source": operator_source})
    return {"revoked": 1, "id": cur["id"]}


def backfill_legacy_api_keys() -> dict:
    """One-time startup backfill for API keys created before explicit grants.

    Copies the owner's currently active bindings to unbound legacy key subjects.
    The meta marker makes this run once; keys created afterwards stay ungranted.
    """
    c = db.conn()
    # api_tokens belongs to the mgmt main DB; authz tables may live in their own
    # sqlite connection in local/test setups, so read token facts from the main DB.
    from src.kernel import session_manager as _sm
    _main = _sm.db
    # The cutoff freezes the legacy key set; later-created keys are never auto-granted.
    # No completion marker: reconcile may add owner bindings after startup, so each
    # startup retries keys still lacking active bindings.
    row = c.execute("SELECT v FROM grape_t_auth_meta WHERE k='api_key_legacy_backfill_cutoff'").fetchone()
    if row:
        cutoff = int(row["v"] or 0)
    else:
        max_row = _main.execute("SELECT COALESCE(MAX(id),0) AS n FROM api_tokens").fetchone()
        cutoff = int((max_row[0] if max_row else 0) or 0)
        c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES('api_key_legacy_backfill_cutoff', ?)", (str(cutoff),))
        c.commit()
    import uuid as _uuid
    keys = _main.execute("SELECT id, user_id FROM api_tokens WHERE revoked=0 AND id <= ? ORDER BY id", (cutoff,)).fetchall()
    copied = 0
    failed = 0
    for k in keys:
        kid, owner = str(k[0]), str(k[1] or "")
        if not owner:
            continue
        ref = f"key:{kid}"
        if not get_subject(ref):
            upsert_subject(ref, "service", accountable=owner, origin="legacy-backfill")
        sub = get_subject(ref)
        if not sub or c.execute(
                "SELECT 1 FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1 LIMIT 1",
                (sub["id"],)).fetchone():
            continue
        owner_sub = get_subject(f"grape:{owner}")
        if not owner_sub:
            continue
        rows = c.execute(
            "SELECT bundle_id, scope_ref, exclusions, template_version, caps_snapshot, valid_from, valid_until, layer"
            " FROM grape_t_auth_binding WHERE subject_id=? AND status='active' AND active_flag=1"
            " AND (valid_until IS NULL OR valid_until > ?)",
            (owner_sub["id"], now())).fetchall()
        for b in rows:
            try:
                c.execute(
                    "INSERT INTO grape_t_auth_binding"
                    " (id,subject_id,bundle_id,scope_ref,exclusions,template_version,caps_snapshot,"
                    " granted_by,status,valid_from,valid_until,layer,active_flag)"
                    " VALUES(?,?,?,?,?,?,?,'legacy-api-key-backfill','active',?,?,?,1)",
                    (str(_uuid.uuid4()), sub["id"], b["bundle_id"], b["scope_ref"], b["exclusions"],
                     b["template_version"], b["caps_snapshot"], b["valid_from"], b["valid_until"], b["layer"]),
                )
                copied += 1
            except Exception as exc:  # noqa: BLE001 - keep backfilling other rows, but surface failures
                failed += 1
                from src.kernel.config import log as _log
                _log.warning(
                    f"[AUTHZ] legacy api key backfill failed key={ref} owner=grape:{owner} "
                    f"bundle={b['bundle_id']} scope={b['scope_ref']}: {exc}")
    c.commit()
    if copied or failed:
        _audit_change("authz_legacy_api_key_backfill",
                      {"copied": copied, "failed": failed, "cutoff": cutoff})
    if failed:
        from src.kernel.config import log as _log
        _log.warning(
            f"[AUTHZ] legacy api key backfill completed with failures: copied={copied} failed={failed} cutoff={cutoff}")
    return {"skipped": False, "copied": copied, "failed": failed}


def set_org_default(org_id: str, mode: str) -> None:
    if mode not in ("none", "selected", "all", "members"):
        raise ValueError("ORG_DEFAULT_INVALID")
    c = db.conn()
    c.execute("DELETE FROM grape_t_auth_meta WHERE k=?", (f"org_default:{org_id}",))
    c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES(?,?)", (f"org_default:{org_id}", mode))
    c.commit()
    _audit_change("authz_org_default_changed", {"org_id": org_id, "mode": mode})


def org_default(org_id: str) -> str:
    row = db.conn().execute(
        "SELECT v FROM grape_t_auth_meta WHERE k=?", (f"org_default:{org_id}",)
    ).fetchone()
    return row["v"] if row else "none"


def add_org_repo(org_id: str, repo_key: str, default_read: bool = True) -> None:
    """记录单仓默认（selected/members 白名单）；真源仍是 managed_repos，这里只存开关。"""
    c = db.conn()
    key = f"repo_default:{org_id}:{repo_key}"
    value = "1" if default_read else "0"
    if c.dialect == "mysql":
        c.execute("REPLACE INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, value))
    else:
        c.execute("INSERT OR REPLACE INTO grape_t_auth_meta(k,v) VALUES(?,?)", (key, value))
    c.commit()
    _audit_change("authz_repo_default_changed", {"org_id": org_id, "repo_key": repo_key,
                                                  "default_read": bool(default_read)})


# ------------------------------------------------------------------ 授予计算

def _scope_layer(scope_ref: str) -> str:
    if scope_ref == "platform":
        return "platform"
    if scope_ref == "global" or scope_ref.startswith("global:"):
        return "global"
    if "/repo:" in scope_ref:
        return "resource"
    return "org"


_LAYER_PRIORITY = {"resource": 0, "org": 1, "platform": 2, "global": 3}
_ADMIN_BUNDLES = {"org-owner", "org-admin", "platform-admin"}


def _scope_candidates(scope_ref: str) -> set[str]:
    out = {scope_ref}
    if "/repo:" in scope_ref:
        out.add(scope_ref.split("/repo:")[0])
        out.add("platform")
    elif scope_ref.startswith("org:"):
        out.add("platform")
    return out


def _active_bindings_nearest(subject_id: str, scope_ref: str) -> list[dict]:
    """最近一层：命中层整体接管；同层并集；管理员包始终叠加。"""
    rows = db.conn().execute(
        "SELECT b.*, u.code AS bundle_code, u.selector, u.version AS bundle_version"
        " FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.subject_id=? AND b.status='active'"
        " AND (b.valid_until IS NULL OR b.valid_until > ?)",
        (subject_id, now()),
    ).fetchall()
    cands = [dict(r) for r in rows
             if (r["scope_ref"] or "") in _scope_candidates(scope_ref)]
    if not cands:
        return []
    for row in cands:
        row["_layer"] = row.get("layer") or _scope_layer(row["scope_ref"])
    nearest = min(_LAYER_PRIORITY.get(r["_layer"], 9) for r in cands)
    picked = [r for r in cands if _LAYER_PRIORITY.get(r["_layer"], 9) == nearest]
    seen = {r["id"] for r in picked}
    for r in cands:
        if r["bundle_code"] in _ADMIN_BUNDLES and r["id"] not in seen:
            picked.append(r)
            seen.add(r["id"])
    return picked


def _active_bindings(subject_id: str, scope_ref: str) -> list[dict]:
    rows = db.conn().execute(
        "SELECT b.*, u.code AS bundle_code, u.selector, u.version AS bundle_version"
        " FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE b.subject_id=? AND b.scope_ref=? AND b.status='active'"
        " AND (b.valid_until IS NULL OR b.valid_until > ?)",
        (subject_id, scope_ref, now()),
    ).fetchall()
    return [dict(r) for r in rows]


def _binding_caps(row: dict, cap_map: dict[str, dict] | None = None) -> set[str]:
    snap = row.get("caps_snapshot")
    caps = set(_json_list(snap)) if snap else bundle_caps(
        {"id": row["bundle_id"], "selector": row.get("selector")}, cap_map
    )
    return caps - set(_json_list(row.get("exclusions")))


def caps_for(subject_id: str, scope_ref: str) -> set[str]:
    """按最近一层取绑定（v3 就近覆盖），返回能力集合。"""
    return _caps_from_rows(_active_bindings(subject_id, scope_ref))


def _caps_from_rows(rows: list[dict], cap_map: dict[str, dict] | None = None) -> set[str]:
    caps: set[str] = set()
    for row in rows:
        caps |= _binding_caps(row, cap_map)
    return caps


def caps_for_pairs(scope_pairs: list[tuple[str, str]]) -> dict[tuple[str, str], set[str]]:
    """一次查询多个 (subject_id, scope_ref) 的能力集合（与 caps_for 同语义）。"""
    pairs = sorted({(str(sid), str(scope)) for sid, scope in scope_pairs if sid and scope})
    if not pairs:
        return {}
    scopes_by_subject: dict[str, set[str]] = {}
    for sid, scope in pairs:
        scopes_by_subject.setdefault(sid, set()).add(scope)
    subjects = sorted(scopes_by_subject)
    ph_subjects = ",".join("?" for _ in subjects)
    rows = db.conn().execute(
        "SELECT b.*, u.code AS bundle_code, u.selector, u.version AS bundle_version"
        " FROM grape_t_auth_binding b JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        f" WHERE b.subject_id IN ({ph_subjects}) AND b.status='active'"
        " AND (b.valid_until IS NULL OR b.valid_until > ?)",
        (*subjects, now()),
    ).fetchall()
    grouped: dict[tuple[str, str], list[dict]] = {}
    selector_rows: list[dict] = []
    bundle_ids: set[str] = set()
    for raw in rows:
        row = dict(raw)
        sid = str(row.get("subject_id") or "")
        scope = str(row.get("scope_ref") or "")
        if scope not in scopes_by_subject.get(sid, set()):
            continue
        grouped.setdefault((sid, scope), []).append(row)
        if not row.get("caps_snapshot"):
            if row.get("selector"):
                selector_rows.append(row)
            elif row.get("bundle_id"):
                bundle_ids.add(str(row["bundle_id"]))
    caps_by_bundle: dict[str, set[str]] = {}
    if bundle_ids:
        ordered_bundles = sorted(bundle_ids)
        ph_bundles = ",".join("?" for _ in ordered_bundles)
        cap_rows = db.conn().execute(
            "SELECT bundle_id, capability_code FROM grape_t_auth_bundle_capability"
            f" WHERE bundle_id IN ({ph_bundles})",
            tuple(ordered_bundles),
        ).fetchall()
        for cr in cap_rows:
            caps_by_bundle.setdefault(str(cr["bundle_id"]), set()).add(
                str(cr["capability_code"]))
    cap_map = _capability_catalog() if selector_rows else None
    result: dict[tuple[str, str], set[str]] = {}
    for pair in pairs:
        caps: set[str] = set()
        for row in grouped.get(pair, []):
            snap = row.get("caps_snapshot")
            if snap:
                row_caps = set(_json_list(snap))
            elif row.get("selector"):
                row_caps = expand_selector(json.loads(row["selector"]), cap_map)
            else:
                row_caps = set(caps_by_bundle.get(str(row.get("bundle_id") or ""), set()))
            caps |= row_caps - set(_json_list(row.get("exclusions")))
        result[pair] = caps
    return result


def _is_member(subject: dict, org_id: str) -> bool:
    kind = subject.get("kind")
    c = db.conn()
    if kind == "service":
        row = c.execute(
            "SELECT 1 FROM grape_t_auth_binding WHERE subject_id=? AND status='active'"
            " AND (valid_until IS NULL OR valid_until > ?)"
            " AND (scope_ref=? OR scope_ref LIKE ?)",
            (subject["id"], now(), f"org:{org_id}", f"org:{org_id}/repo:%"),
        ).fetchone()
        return row is not None
    row = c.execute(
        "SELECT 1 FROM grape_t_auth_binding WHERE subject_id=? AND status='active'"
        " AND (valid_until IS NULL OR valid_until > ?) AND scope_ref=?",
        (subject["id"], now(), f"org:{org_id}"),
    ).fetchone()
    return row is not None


def default_caps(subject: dict, scope_ref: str,
                 cap_map: dict[str, dict] | None = None) -> set[str]:
    """组织默认档：只读基线，只给 repo 域 mutating=0 的能力；服务主体不吃（FR-16）。"""
    if subject.get("kind") == "service":
        return set()
    parts = _parse_scope(scope_ref)
    org, repo = parts.get("org"), parts.get("repo")
    if not org or not repo:
        return set()
    mode = org_default(org)
    if mode == "none":
        return set()
    # FR-06：默认档必须校验仓库归属——归属未知即 fail-closed（all 也不放行）
    row = db.conn().execute(
        "SELECT v FROM grape_t_auth_meta WHERE k=?", (f"repo_default:{org}:{repo}",)
    ).fetchone()
    if not row:
        return set()
    default_read = str(row["v"]) != "0"
    if mode in ("selected", "members") and not default_read:
        return set()
    if not _is_member(subject, org):
        return set()
    if cap_map is not None:
        return {str(c["code"]) for c in cap_map.values()
                if c.get("domain") == "repo" and int(c.get("mutating") or 0) == 0
                and (c.get("lifecycle") or "active") == "active"}
    rows = db.conn().execute(
        "SELECT code FROM grape_t_auth_capability"
        " WHERE domain='repo' AND mutating=0 AND lifecycle='active'"
    ).fetchall()
    return {r["code"] for r in rows}


def _credential_allowed(cap: dict, credential: dict) -> bool:
    need = str(cap.get("requires_credential") or "any")
    if need == "any":
        return True
    kind = str(credential.get("kind") or "")
    return kind in {x.strip() for x in need.split("|") if x.strip()}


def narrow(caps: set[str], scope_ref: str, credential: dict,
           cap_map: dict[str, dict] | None = None) -> tuple[set[str], str, str]:
    """三轴收窄：范围 → 档位 → 凭据类型。返回 (caps, reason, matched)。"""
    scopes = credential.get("scopes") or []
    if scopes and scope_ref not in scopes:
        return set(), SCOPE_OUT_OF_CREDENTIAL, f"范围不在白名单：{scope_ref}"
    tier = str(credential.get("tier") or "write")
    if tier == "deny":
        return set(), CREDENTIAL_NARROWED, "凭据档位=deny"
    out: set[str] = set()
    for code in caps:
        cap = cap_map.get(code) if cap_map is not None else get_capability(code)
        if not cap:
            continue
        if tier == "read" and int(cap.get("mutating") or 0):
            continue
        if not _credential_allowed(cap, credential):
            return set(), CREDENTIAL_KIND_NOT_ALLOWED, f"凭据类型不足：{code}"
        out.add(code)
    if tier == "read" and out != caps:
        return out, CREDENTIAL_NARROWED, "只读凭据不能执行写操作"
    return out, "", ""


# ------------------------------------------------------------------ 判定

def decide(req: dict) -> dict:
    """判定链 0–6；外包 A13 可观测（Metrics + Tempo span + Pyroscope feature）。"""
    from src.domains.authz.observability import observe_decision
    from src.kernel.otel import annotate_current_span, feature_span
    from src.kernel.profiling import feature_profile

    started = time.perf_counter()
    with feature_span("authz.decide", {
            "authz.capability": str(req.get("capability") or "")[:80],
            "authz.scope": str(req.get("scope") or "")[:120],
    }), feature_profile({"feature": "authz", "operation": "decide"}):
        res = _decide_impl(req)
        annotate_current_span(**{
            "authz.allow": bool(res.get("allow")),
            "authz.reason": str(res.get("reason") or "")[:80],
        })
        observe_decision(bool(res.get("allow")), str(res.get("reason") or ""),
                         time.perf_counter() - started)
        return res


def _decide_impl(req: dict) -> dict:
    """判定链 0–6。req: subject / actor? / capability / scope / credential? / task_id?"""
    cap_map = _capability_catalog()
    subject = get_subject(req.get("subject", ""))
    if not subject or subject.get("status") != "active":
        return _d(False, SUBJECT_DISABLED)
    credential = dict(req.get("credential") or {})
    actor_ref = req.get("actor")
    actor = get_subject(actor_ref) if actor_ref else None
    if subject["kind"] == "agent" and not actor:
        return _d(False, ACTOR_MISSING)
    eff = actor or subject

    cap = cap_map.get(str(req.get("capability", "")))
    if not cap:
        return _d(False, UNKNOWN_CAPABILITY)
    if cap.get("lifecycle") != "active":
        return _d(False, CAPABILITY_RETIRED)

    scope_ref = req.get("scope", "")
    domain = scope_domain(scope_ref)
    if not domain:
        return _d(False, SCOPE_INVALID)

    if domain == "self":
        if subject["kind"] != "human" or (actor and actor["id"] != subject["id"]):
            return _d(False, SELF_SCOPE_DENIED)
        return _d(True, ALLOW, "self 域：本人 + human")

    parts = _parse_scope(scope_ref)
    if domain in ("org", "repo"):
        org_id = parts.get("org", "")
        if not _is_member(eff, org_id):
            return _d(False, NOT_MEMBER)
    if domain == "repo" and not parts.get("repo"):
        return _d(False, SCOPE_INVALID)

    rows = _active_bindings_nearest(eff["id"], scope_ref)
    caps = _caps_from_rows(rows, cap_map)
    # 资源层绑定存在时，它就是最近一层，默认档不再并入；否则默认档兜底。
    repo_bound = any(_scope_layer(r["scope_ref"]) == "resource" for r in rows)
    has_binding = repo_bound
    if domain == "repo" and not repo_bound:
        caps |= default_caps(eff, scope_ref, cap_map)

    if cap["code"] not in caps:
        # 只有「该 scope 一条绑定都没有 + 默认档 none」才归因到默认档；
        # 有绑定但不够 → 档位/能力不足，不许把两种原因混报。
        if domain == "repo" and not has_binding and org_default(parts.get("org", "")) == "none":
            return _d(False, ORG_DEFAULT_NONE, "组织默认档为 none 且无匹配包")
        return _d(False, TIER_INSUFFICIENT, f"未命中包：{cap['code']}")

    narrowed, reason, matched = narrow(caps, scope_ref, credential, cap_map)
    if reason:
        return _d(False, reason, matched)
    if cap["code"] not in narrowed:
        return _d(False, CREDENTIAL_NARROWED, "凭据收窄后不足")

    return _d(True, ALLOW, "命中包")


def _d(allow: bool, reason: str, matched: str = "") -> dict:
    return {"allow": allow, "reason": reason, "matched": matched}


def log_decision(req: dict, res: dict) -> None:
    """写判定流水；外包 A13 可观测（Metrics + Tempo span + Pyroscope feature）。"""
    from src.domains.authz.observability import observe_decision_log_write
    from src.kernel.otel import feature_span
    from src.kernel.profiling import feature_profile

    with feature_span("authz.log_decision", {
            "authz.allow": bool(res.get("allow")),
            "authz.reason": str(res.get("reason") or "")[:80],
    }), feature_profile({"feature": "authz", "operation": "log_decision"}):
        try:
            _log_decision_impl(req, res)
        except Exception:
            observe_decision_log_write(False)
            raise
        observe_decision_log_write(True)


def _log_decision_impl(req: dict, res: dict) -> None:
    subject = get_subject(req.get("subject", ""))
    actor = get_subject(req.get("actor", "")) if req.get("actor") else None
    db.conn().execute(
        "INSERT INTO grape_t_auth_decision_log(id,ts,actor_id,subject_id,capability,scope_ref,"
        " task_id,credential_kind,allow,reason,matched) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (_new_id(), now(), actor["id"] if actor else "", subject["id"] if subject else "",
         req.get("capability") or "", req.get("scope") or "", req.get("task_id") or "",
         str((req.get("credential") or {}).get("kind") or ""),
         1 if res["allow"] else 0, res["reason"], res.get("matched", "")),
    )
    db.conn().commit()


# 判定流水留存窗口：<undecided: 需要业务留存要求或流水增长率实测>；
# 未显式配置 GRAPE_AUTHZ_DECISION_RETENTION_DAYS 时不回收（无默认窗口），
# mgmt 进程小时级回收仅在显式配置窗口后生效。
def decision_retention_days() -> int | None:
    raw = os.environ.get("GRAPE_AUTHZ_DECISION_RETENTION_DAYS", "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
        return value if value > 0 else None
    except ValueError:
        return None


def prune_decisions(days: int | None = None) -> int:
    """删除超过留存窗口的判定流水，返回删除行数；未配置或 <= 0 表示不回收。"""
    window = decision_retention_days() if days is None else int(days)
    if window is None or window <= 0:
        return 0
    cursor = db.conn().execute(
        "DELETE FROM grape_t_auth_decision_log WHERE ts < ?", (now() - window * 86400,)
    )
    deleted = cursor.rowcount
    db.conn().commit()
    return deleted


# ------------------------------------------------------------------ 目录 / 包 / 绑定（配置面）

ACTION_SET = {
    "read", "list", "create", "write", "delete", "push",
    "review", "merge", "invoke", "grant", "revoke",
}


def validate_capability_code(code: str) -> tuple[str, str, str]:
    import re

    parts = str(code or "").split(".")
    if len(parts) != 3:
        raise ValueError("CAP_NAME_INVALID")
    domain, resource, action = parts
    if domain not in SCOPE_DOMAINS:
        raise ValueError("CAP_DOMAIN_INVALID")
    if action not in ACTION_SET:
        raise ValueError("CAP_ACTION_INVALID")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", resource):
        raise ValueError("CAP_RESOURCE_INVALID")
    return domain, resource, action


def registry_sync(module: str, capabilities: list[dict]) -> dict:
    """manifest 同步：登记新能力码（幂等）；retired 不可复活。"""
    c = db.conn()
    applied: list[str] = []
    rejected: list[dict] = []
    retired: list[str] = []
    for item in capabilities or []:
        code = str((item or {}).get("code") or "")
        try:
            domain, resource, action = validate_capability_code(code)
            scope = str((item or {}).get("scope") or domain)
            if scope != domain:
                raise ValueError("CAP_SCOPE_MISMATCH")
        except ValueError as exc:
            rejected.append({"code": code, "reason": str(exc)})
            continue
        existing = get_capability(code)
        if existing and existing.get("lifecycle") == "retired":
            rejected.append({"code": code, "reason": "CAPABILITY_RETIRED"})
            continue
        lifecycle = str((item or {}).get("lifecycle") or (existing or {}).get("lifecycle") or "active")
        if lifecycle == "retired":
            retired.append(code)
        prefix = "REPLACE INTO" if c.dialect == "mysql" else "INSERT OR REPLACE INTO"
        c.execute(
            f"{prefix} grape_t_auth_capability"
            "(code,domain,resource,action,mutating,requires_credential,lifecycle,min_tier,module)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (code, domain, resource, action,
             int((item or {}).get("mutating", 1)),
             str((item or {}).get("requires_credential") or (existing or {}).get("requires_credential") or "any"),
             lifecycle, (item or {}).get("min_tier") or (existing or {}).get("min_tier"),
             module or str((item or {}).get("module") or "")),
        )
        applied.append(code)
    c.commit()
    if applied:
        _invalidate_capability_catalog()
        _bump()
    return {"applied": applied, "retired": retired, "rejected": rejected}


def list_capabilities(domain: str = "") -> list[dict]:
    sql = "SELECT * FROM grape_t_auth_capability"
    params: tuple = ()
    if domain:
        sql += " WHERE domain=?"
        params = (domain,)
    sql += " ORDER BY domain, resource, action"
    out = []
    for r in db.conn().execute(sql, params).fetchall():
        item = dict(r)
        item["name_zh"] = cap_label_zh(item["code"])
        item["category"] = CAP_CATEGORY_ZH.get(item.get("resource", ""), "其他")
        out.append(item)
    return out


def list_bundles(org_id: str = "") -> list[dict]:
    rows = db.conn().execute(
        "SELECT u.*,"
        " (SELECT COUNT(*) FROM grape_t_auth_bundle_capability x WHERE x.bundle_id=u.id) AS caps_static,"
        " (SELECT COUNT(*) FROM grape_t_auth_binding b"
        "   WHERE b.bundle_id=u.id AND b.status='active') AS refs"
        " FROM grape_t_auth_bundle u WHERE (u.org_id='' OR u.org_id=?) ORDER BY u.code",
        (org_id,),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        if item.get("selector"):
            try:
                item["selector"] = json.loads(item["selector"])
            except Exception:  # noqa: BLE001
                pass
        item["name_zh"] = BUNDLE_LABELS_ZH.get(item["code"], item["code"])
        out.append(item)
    return out


def _bundle_capability_items(bundle: dict, cap_map: dict[str, dict],
                             preloaded_caps: set[str] | None = None) -> list[dict]:
    items = []
    codes = bundle_caps(bundle, cap_map) if bundle.get("selector") else (
        preloaded_caps if preloaded_caps is not None else bundle_caps(bundle)
    )
    for cap_code in sorted(codes):
        cap = cap_map.get(cap_code)
        if not cap:
            continue
        items.append({
            "code": cap_code,
            "name_zh": cap_label_zh(cap_code),
            "mutating": int(cap.get("mutating") or 0),
            "category": CAP_CATEGORY_ZH.get(cap.get("resource", ""), "其他"),
            "domain": cap.get("domain", ""),
        })
    return items


def _bundle_detail(bundle: dict, cap_map: dict[str, dict],
                   preloaded_caps: set[str] | None = None) -> dict:
    return {"code": bundle["code"], "is_system": int(bundle.get("is_system") or 0),
            "items": _bundle_capability_items(bundle, cap_map, preloaded_caps)}


def bundle_capability_details(code: str, org_id: str = "") -> dict:
    """角色详情：展开 selector 后的能力项（含中文名/分类/读写）。"""
    bundle = get_bundle(code, org_id) or get_bundle(code, "")
    if not bundle:
        raise ValueError("UNKNOWN_BUNDLE")
    return _bundle_detail(bundle, _capability_catalog())


def bundle_capability_details_batch(codes: list[str], org_id: str = "") -> dict[str, dict]:
    """批量角色详情：角色与能力目录各查一次，避免逐角色 N 次查询。"""
    if not codes:
        return {}
    rows = db.conn().execute(
        "SELECT * FROM grape_t_auth_bundle WHERE org_id IN (?, '')", (org_id,)
    ).fetchall()
    bundles: dict[str, dict] = {}
    for row in rows:
        item = dict(row)
        code = str(item["code"])
        if code not in bundles or str(item.get("org_id") or "") == org_id:
            bundles[code] = item
    cap_map = _capability_catalog()
    caps_by_bundle: dict[str, set[str]] = {}
    bundle_ids = [str(b["id"]) for b in bundles.values()]
    if bundle_ids:
        ph = ",".join("?" for _ in bundle_ids)
        cap_rows = db.conn().execute(
            f"SELECT bundle_id, capability_code FROM grape_t_auth_bundle_capability"
            f" WHERE bundle_id IN ({ph})", tuple(bundle_ids),
        ).fetchall()
        for row in cap_rows:
            caps_by_bundle.setdefault(str(row["bundle_id"]), set()).add(str(row["capability_code"]))
    out: dict[str, dict] = {}
    for code in codes:
        bundle = bundles.get(code)
        if not bundle:
            raise ValueError(f"UNKNOWN_BUNDLE:{code}")
        out[code] = _bundle_detail(bundle, cap_map, caps_by_bundle.get(str(bundle["id"]), set()))
    return out


def update_bundle(code: str, org_id: str = "", selector: dict | None = None,
                  capabilities: list[str] | None = None) -> dict:
    bundle = get_bundle(code, org_id)
    if not bundle:
        raise ValueError("UNKNOWN_BUNDLE")
    if int(bundle.get("is_system") or 0):
        raise ValueError("BUNDLE_SYSTEM_READONLY")
    if selector is not None:
        _validate_selector(selector)
    c = db.conn()
    version = int(bundle["version"]) + 1
    c.execute(
        "UPDATE grape_t_auth_bundle SET version=?, selector=? WHERE id=?",
        (version, json.dumps(selector, ensure_ascii=False) if selector is not None else bundle.get("selector"),
         bundle["id"]),
    )
    if capabilities is not None:
        codes = sorted({str(x) for x in capabilities if str(x)})
        for code_item in codes:
            if not get_capability(code_item):
                raise ValueError(f"UNKNOWN_CAPABILITY: {code_item}")
        c.execute("DELETE FROM grape_t_auth_bundle_capability WHERE bundle_id=?", (bundle["id"],))
        for code_item in codes:
            c.execute(
                "INSERT INTO grape_t_auth_bundle_capability(bundle_id,capability_code) VALUES(?,?)",
                (bundle["id"], code_item),
            )
    c.commit()
    _audit_change("authz_bundle_updated", {"code": code, "org_id": org_id, "version": version,
                                           "capabilities": capabilities})
    return {"id": bundle["id"], "code": code, "version": version}


def delete_bundle(code: str, org_id: str = "") -> dict:
    bundle = get_bundle(code, org_id)
    if not bundle:
        raise ValueError("UNKNOWN_BUNDLE")
    if int(bundle.get("is_system") or 0):
        raise ValueError("BUNDLE_SYSTEM_READONLY")
    c = db.conn()
    used = c.execute(
        "SELECT COUNT(*) AS n FROM grape_t_auth_binding WHERE bundle_id=? AND status='active'",
        (bundle["id"],),
    ).fetchone()["n"]
    if used:
        raise ValueError("BUNDLE_IN_USE")
    c.execute("DELETE FROM grape_t_auth_bundle_capability WHERE bundle_id=?", (bundle["id"],))
    c.execute("DELETE FROM grape_t_auth_bundle WHERE id=?", (bundle["id"],))
    c.commit()
    _audit_change("authz_bundle_deleted", {"code": code, "org_id": org_id})
    return {"deleted": 1, "code": code}


def list_bindings(scope_ref: str = "", subject_ref: str = "", limit: int | None = None,
                  *, with_capabilities: bool = False) -> list[dict]:
    sql = (
        "SELECT b.id, b.subject_id, s.external_ref AS subject_ref, b.bundle_id,"
        " u.code AS bundle_code,"
        " b.scope_ref, b.exclusions, b.template_version, b.status, b.valid_from, b.valid_until,"
        " b.granted_by"
        " FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        " WHERE 1=1"
    )
    params: list[Any] = []
    if scope_ref:
        sql += " AND b.scope_ref=?"
        params.append(scope_ref)
    if subject_ref:
        sql += " AND s.external_ref=?"
        params.append(subject_ref)
    sql += " ORDER BY b.scope_ref, u.code"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    items = [dict(r) for r in db.conn().execute(sql, tuple(params)).fetchall()]
    return _attach_binding_capabilities(items) if with_capabilities else items


def list_bindings_for_subjects(subject_refs: list[str], limit: int | None = None,
                              *, with_capabilities: bool = False) -> list[dict]:
    """按一组 subject_ref 查询绑定（SQL IN，避免全量读取后过滤）。"""
    refs = [str(x) for x in subject_refs if str(x)]
    if not refs:
        return []
    placeholders = ",".join("?" for _ in refs)
    sql = (
        "SELECT b.id, b.subject_id, s.external_ref AS subject_ref, b.bundle_id,"
        " u.code AS bundle_code, u.org_id AS bundle_org,"
        " b.scope_ref, b.exclusions, b.template_version, b.status, b.valid_from, b.valid_until,"
        " b.granted_by"
        " FROM grape_t_auth_binding b"
        " JOIN grape_t_auth_subject s ON s.id=b.subject_id"
        " JOIN grape_t_auth_bundle u ON u.id=b.bundle_id"
        f" WHERE s.external_ref IN ({placeholders})"
        " ORDER BY b.scope_ref, u.code"
    )
    params: list[Any] = list(refs)
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    items = [dict(r) for r in db.conn().execute(sql, tuple(params)).fetchall()]
    return _attach_binding_capabilities(items) if with_capabilities else items


def _attach_binding_capabilities(items: list[dict]) -> list[dict]:
    """Resolve each binding's own bundle (by id) so callers never guess its org."""
    if not items:
        return items
    bundle_ids = sorted({str(it.get("bundle_id") or "") for it in items if it.get("bundle_id")})
    if not bundle_ids:
        for it in items:
            it["capabilities"] = []
        return items
    conn = db.conn()
    ph = ",".join("?" for _ in bundle_ids)
    bundle_rows = conn.execute(
        f"SELECT * FROM grape_t_auth_bundle WHERE id IN ({ph})", tuple(bundle_ids)
    ).fetchall()
    bundles = {str(r["id"]): dict(r) for r in bundle_rows}
    cap_rows = conn.execute(
        "SELECT bundle_id, capability_code FROM grape_t_auth_bundle_capability"
        f" WHERE bundle_id IN ({ph})", tuple(bundle_ids)
    ).fetchall()
    static_caps: dict[str, set[str]] = {}
    for r in cap_rows:
        static_caps.setdefault(str(r["bundle_id"]), set()).add(str(r["capability_code"]))
    cap_map = _capability_catalog()
    cache: dict[str, list[dict]] = {}
    for it in items:
        bid = str(it.get("bundle_id") or "")
        bundle = bundles.get(bid)
        if not bundle:
            it["capabilities"] = []
            continue
        if bid not in cache:
            cache[bid] = _bundle_capability_items(bundle, cap_map, static_caps.get(bid))
        it["capabilities"] = cache[bid]
    return items


# <undecided: 需要单页规模实测>；limit 为 None 时不附加 LIMIT（不设默认上限）。
def list_subjects(kind: str = "", q: str = "", limit: int | None = None) -> list[dict]:
    sql = "SELECT id,kind,external_ref,status,accountable,origin FROM grape_t_auth_subject WHERE 1=1"
    params: list[Any] = []
    if kind:
        sql += " AND kind=?"
        params.append(kind)
    if q:
        sql += " AND external_ref LIKE ?"
        params.append(f"{q}%")
    sql += " ORDER BY external_ref"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(r) for r in db.conn().execute(sql, tuple(params)).fetchall()]


def set_subject_status(external_ref: str, status: str) -> dict:
    if status not in ("active", "disabled"):
        raise ValueError("SUBJECT_STATUS_INVALID")
    c = db.conn()
    c.execute(
        "UPDATE grape_t_auth_subject SET status=? WHERE external_ref=?", (status, external_ref)
    )
    c.commit()
    _audit_change("authz_subject_status_changed",
                  {"subject": external_ref, "status": status})
    row = c.execute(
        "SELECT id FROM grape_t_auth_subject WHERE external_ref=?", (external_ref,)
    ).fetchone()
    return {"updated": 1 if row else 0, "id": row["id"] if row else ""}


# <undecided: 需要单页规模实测>；limit 为 None 时不附加 LIMIT（不设默认上限）。
def list_decisions(scope: str = "", reason: str = "", since: float = 0.0,
                   limit: int | None = None, subject_ref: str = "") -> list[dict]:
    sql = (
        "SELECT d.* FROM grape_t_auth_decision_log d"
        " LEFT JOIN grape_t_auth_subject s ON s.id=d.subject_id WHERE d.ts>=?"
    )
    params: list[Any] = [float(since or 0)]
    if scope:
        sql += " AND d.scope_ref=?"
        params.append(scope)
    if reason:
        sql += " AND d.reason=?"
        params.append(reason)
    if subject_ref:
        sql += " AND s.external_ref=?"
        params.append(subject_ref)
    sql += " ORDER BY d.ts DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [dict(r) for r in db.conn().execute(sql, tuple(params)).fetchall()]


def effective(subject_ref: str, capability: str, scope: str, actor: str = "",
              credential_kind: str = "jwt", tier: str = "write") -> dict:
    """解释面：不写审计，只回答命中链路（支持按凭据类型/档位解释）。"""
    req = {
        "subject": subject_ref, "capability": capability, "scope": scope,
        "actor": actor or None, "credential": {"kind": credential_kind, "tier": tier},
    }
    res = decide(req)
    subject = get_subject(subject_ref)
    eff = get_subject(actor) if actor else subject
    caps = caps_for(eff["id"], scope) if eff else set()
    return {
        **res,
        "grants": sorted(caps),
        "binding_version": binding_version(),
    }


# ------------------------------------------------------------------ 种子（测试与首启）

SEED_CAPABILITIES: list[tuple[str, str, str, str, int, str]] = [
    ("repo.code.read", "repo", "code", "read", 0, "any"),
    ("repo.code.push", "repo", "code", "push", 1, "any"),
    ("repo.code.delete", "repo", "code", "delete", 1, "any"),
    # 标签 / 里程碑治理（maintainer 及以上）
    ("repo.label.write", "repo", "label", "write", 1, "jwt|key"),
    ("repo.milestone.write", "repo", "milestone", "write", 1, "jwt|key"),
    ("repo.issue.read", "repo", "issue", "read", 0, "any"),
    ("repo.issue.create", "repo", "issue", "create", 1, "any"),
    ("repo.issue.delete", "repo", "issue", "delete", 1, "any"),
    ("repo.issue.close", "repo", "issue", "close", 1, "any"),
    ("repo.issue.update", "repo", "issue", "update", 1, "any"),
    ("repo.comment.read", "repo", "comment", "read", 0, "any"),
    ("repo.comment.create", "repo", "comment", "create", 1, "any"),
    ("repo.comment.update", "repo", "comment", "update", 1, "any"),
    ("repo.comment.delete", "repo", "comment", "delete", 1, "any"),
    ("repo.pull_request.read", "repo", "pull_request", "read", 0, "any"),
    ("repo.pull_request.create", "repo", "pull_request", "create", 1, "any"),
    ("repo.pull_request.update", "repo", "pull_request", "update", 1, "any"),
    ("repo.task.read", "repo", "task", "read", 0, "any"),
    ("repo.task.cancel", "repo", "task", "cancel", 1, "any"),
    ("repo.settings.write", "repo", "settings", "write", 1, "any"),
    ("repo.pull_request.merge", "repo", "pull_request", "merge", 1, "jwt"),
    ("repo.pull_request.delete", "repo", "pull_request", "delete", 1, "jwt|key"),
    ("repo.settings.read", "repo", "settings", "read", 0, "any"),
    ("repo.settings.delete", "repo", "settings", "delete", 1, "any"),
    ("org.member.read", "org", "member", "read", 0, "any"),
    ("org.member.grant", "org", "member", "grant", 1, "jwt|key"),
    ("org.member.create", "org", "member", "create", 1, "jwt|key"),
    ("org.member.update", "org", "member", "update", 1, "jwt|key"),
    ("org.member.delete", "org", "member", "delete", 1, "jwt|key"),
    ("org.member.remove", "org", "member", "delete", 1, "jwt|key"),
    ("org.role.read", "org", "role", "read", 0, "any"),
    ("org.role.grant", "org", "role", "grant", 1, "jwt|key"),
    ("org.settings.write", "org", "settings", "write", 1, "jwt|key"),
    ("org.repo.create", "org", "repo", "create", 1, "jwt|key"),
    ("org.repo.update", "org", "repo", "update", 1, "jwt|key"),
    ("org.repo.delete", "org", "repo", "delete", 1, "jwt|key"),
    ("org.repo.transfer", "org", "repo", "transfer", 1, "jwt|key"),
    ("org.audit.read", "org", "audit", "read", 0, "jwt|key"),
    ("org.settings.delete", "org", "settings", "delete", 1, "jwt"),
    ("platform.user.read", "platform", "user", "read", 0, "jwt|key"),
    ("platform.user.write", "platform", "user", "write", 1, "jwt"),
    ("platform.audit.read", "platform", "audit", "read", 0, "jwt|key"),
    ("platform.patrol.invoke", "platform", "patrol", "invoke", 1, "jwt|key"),
    ("platform.config.write", "platform", "config", "write", 1, "jwt|key"),
    ("self.credential.read", "self", "credential", "read", 0, "jwt|key"),
    ("self.credential.write", "self", "credential", "write", 1, "jwt"),
    ("self.credential.delete", "self", "credential", "delete", 1, "jwt"),
    ("self.notification.write", "self", "notification", "write", 1, "jwt"),
    ("self.password.write", "self", "password", "write", 1, "jwt"),
    ("global.skill.read", "global", "skill", "read", 0, "any"),
    # 项目场景（/api/scenes，repo 上下文在 query/会话里）
    ("repo.scene.read", "repo", "scene", "read", 0, "any"),
    ("repo.scene.create", "repo", "scene", "create", 1, "jwt|key"),
    ("repo.scene.update", "repo", "scene", "update", 1, "jwt|key"),
    ("repo.scene.delete", "repo", "scene", "delete", 1, "jwt|key"),
    ("repo.scene.copy", "repo", "scene", "copy", 1, "jwt|key"),
    ("repo.scene.apply", "repo", "scene", "apply", 1, "jwt|key"),
    ("repo.scene.reveal", "repo", "scene", "reveal", 1, "jwt"),
    # 流水线（runtime 进程 /api/pipeline）
    ("repo.pipeline.read", "repo", "pipeline", "read", 0, "any"),
    # 自动化（/api/autopilot）
    ("repo.autopilot.read", "repo", "autopilot", "read", 0, "any"),
    ("repo.autopilot.create", "repo", "autopilot", "create", 1, "jwt|key"),
    ("repo.autopilot.update", "repo", "autopilot", "update", 1, "jwt|key"),
    ("repo.autopilot.delete", "repo", "autopilot", "delete", 1, "jwt|key"),
    ("repo.autopilot.trigger", "repo", "autopilot", "trigger", 1, "jwt|key"),
    ("repo.autopilot.subscribe", "repo", "autopilot", "subscribe", 1, "jwt|key"),
    # 项目知识库（/api/knowledge）
    ("repo.knowledge.read", "repo", "knowledge", "read", 0, "any"),
    ("repo.knowledge.create", "repo", "knowledge", "create", 1, "jwt|key"),
    ("repo.knowledge.update", "repo", "knowledge", "update", 1, "jwt|key"),
    ("repo.knowledge.delete", "repo", "knowledge", "delete", 1, "jwt|key"),
    # 市场场景（/api/scenes/market，平台管理）
    ("platform.scene_market.read", "platform", "scene_market", "read", 0, "jwt|key"),
    ("platform.scene_market.write", "platform", "scene_market", "write", 1, "jwt|key"),
    # IM 渠道（/api/im）
    ("self.im.read", "self", "im", "read", 0, "jwt|key"),
    ("self.im.write", "self", "im", "write", 1, "jwt|key"),
    # Agent 运行时（/api/runtime）
    ("self.runtime.read", "self", "runtime", "read", 0, "jwt|key"),
    ("self.runtime.write", "self", "runtime", "write", 1, "jwt|key"),
    # 可观测性（insight /api/obs）
    ("org.observability.read", "org", "observability", "read", 0, "jwt|key"),
]


def seed_min() -> None:
    """最小种子：能力目录 + 系统包（测试与首启用；生产走 registry/sync）。"""
    c = db.conn()
    ins = "INSERT IGNORE INTO" if c.dialect == "mysql" else "INSERT OR IGNORE INTO"
    for code, domain, resource, action, mutating, cred in SEED_CAPABILITIES:
        c.execute(
            f"{ins} grape_t_auth_capability"
            "(code,domain,resource,action,mutating,requires_credential,lifecycle,module)"
            " VALUES(?,?,?,?,?,?,'active','seed')",
            (code, domain, resource, action, mutating, cred),
        )
    if not c.execute("SELECT 1 FROM grape_t_auth_meta WHERE k='binding_version'").fetchone():
        c.execute("INSERT INTO grape_t_auth_meta(k,v) VALUES('binding_version','1')")
    c.commit()
    _invalidate_capability_catalog()

    for code, actions, exclude in (
        ("repo-viewer", ["repo.*.read"], []),
        ("repo-developer", [
            "repo.*.read",
            "repo.code.push",
            "repo.issue.create", "repo.issue.update",
            "repo.comment.create", "repo.comment.update",
            "repo.pull_request.create", "repo.pull_request.update",
        ], []),
        ("repo-maintainer", [
            "repo.*.read",
            "repo.code.push", "repo.code.delete",
            "repo.issue.create", "repo.issue.update",
            "repo.issue.close", "repo.issue.delete",
            "repo.comment.create", "repo.comment.update", "repo.comment.delete",
            "repo.pull_request.create", "repo.pull_request.update",
            "repo.pull_request.merge", "repo.pull_request.delete",
            "repo.label.write", "repo.milestone.write",
        ], []),
        ("repo-admin", ["repo.*"], []),
        ("org-member", ["org.member.read", "repo.*.read"], []),
        ("org-admin", ["org.member.*", "org.role.grant", "org.settings.write", "org.repo.*", "repo.*.read"], []),
        ("org-owner", ["org.*", "repo.*.read"], []),
        ("personal-owner", ["org.*", "repo.*.read"], []),
        ("platform-admin", ["platform.*"], []),
        ("platform-operator", ["platform.audit.read", "platform.patrol.invoke"], []),
        ("platform-auditor", ["platform.audit.read"], []),
    ):
        sel = {"actions": actions, "exclude": exclude}
        row = c.execute(
            "SELECT id, version FROM grape_t_auth_bundle WHERE code=? AND org_id=''", (code,)
        ).fetchone()
        if row:
            # 已存在的系统角色：重写选择器并重建静态展开，保证部署/重启后自动吸收新能力
            if sel:
                bid = row["id"] if isinstance(row, dict) else row[0]
                c.execute(
                    "UPDATE grape_t_auth_bundle SET selector=?, version=version+1 WHERE id=?",
                    (json.dumps(sel, ensure_ascii=False), bid),
                )
                caps = sorted(expand_selector(sel))
                c.execute(
                    "DELETE FROM grape_t_auth_bundle_capability WHERE bundle_id=?", (bid,)
                )
                for cap in caps:
                    c.execute(
                        "INSERT INTO grape_t_auth_bundle_capability(bundle_id,capability_code)"
                        " VALUES(?,?)",
                        (bid, cap),
                    )
                # 存量 binding 的 caps_snapshot 是授权时快照；系统 bundle 升级后必须同步，
                # 否则 effective 仍按旧快照判 deny。
                c.execute(
                    "UPDATE grape_t_auth_binding SET caps_snapshot=?, template_version=?"
                    " WHERE bundle_id=? AND status='active'",
                    (json.dumps(sorted(caps), ensure_ascii=False), int(row["version"]) + 1 if isinstance(row, dict) else 0, bid),
                )
            continue
        create_bundle(
            code,
            selector=sel,
            is_system=True,
        )
    c.commit()