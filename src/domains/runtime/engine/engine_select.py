
import os

import json

import logging

import random

import threading

import time as _time

import threading

from datetime import datetime, timezone

from src.kernel.host_identity import engine_host
from src.kernel.agent_roles import ROLES, role_to_legacy, to_role
from src.kernel.config import CONFIG_DIR, log
from src.kernel.session_manager import db
from src.kernel.repo_key import repo_key_in_params, repo_key_claim_fold
from src.kernel.org_scope import normalize_org_id
from src.domains.runtime.engine.agent_tags import load_engine_tags
from src.domains.runtime.engine.repo_dispatch_policy import (
    REASON_PRIVATE_REPO_PUBLIC_WORKER,
    REASON_PRIVATE_REPO_UNAVAILABLE,
    REASON_PRIVATE_REPO_UNBOUND,
    _member_private_repo_auth_reason,
    private_repo_dropped_reason,
    private_repo_guard,
    repo_is_private,
)

_ENGINE_SELECTION_PATH = os.path.join(CONFIG_DIR, "engine-selection.json")

_resolve_local_cache: dict = {}

_RESOLVE_LOCAL_TTL = 30.0

_RUNTIME_STALE_SECONDS = int(os.environ.get("RUNTIME_STALE_SECONDS", "100"))

_PRIO_REPO = 10

_PRIO_GLOBAL = 50

_PRIO_LOCAL = 90


def _record_broadcast_drop(reason: str) -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_broadcast_admission
        record_broadcast_admission("reject", reason)
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"broadcast drop observability skipped: {_oe}")


def _record_broadcast_admit() -> None:
    try:
        from src.kernel.runtime_obs_metrics import record_broadcast_admission
        record_broadcast_admission("admit", "ok")
    except (ImportError, AttributeError, TypeError, ValueError) as _oe:
        log.debug(f"broadcast admit observability skipped: {_oe}")


_DEFAULT_ENGINE_ROLE_TAGS: dict = {}

KNOWN_AGENT_ROLES = set(role_to_legacy(r) for r in ROLES) | {"chat"}

_KNOWN_AGENT_ROLES = KNOWN_AGENT_ROLES

def node_agent_role(node) -> str:
    if not isinstance(node, dict):
        return ""
    return (node.get("id") or node.get("tag") or "").strip()

def node_matches_agent_role(node, role) -> bool:
    if not isinstance(node, dict) or not role:
        return False
    target = to_role(role)
    return to_role(node.get("id")) == target or to_role(node.get("tag")) == target

_DEFAULT_ENGINE_TYPES = ("opencode", "hermes", "codearts", "codex")


def known_engine_types() -> list:
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute("SELECT DISTINCT name FROM agent_runtimes WHERE name IS NOT NULL AND name!=''")
            rows = c.fetchall()
    except Exception as e:
        log.warning(f"known_engine_types: dynamic query failed, fallback to defaults: {e}")
        rows = []
    from src.domains.runtime.engine.instances import normalize_engine_name
    names = {normalize_engine_name(str(r[0]).strip()).lower()
             for r in rows if str(r[0] or "").strip()}
    return sorted(names) if names else sorted(_DEFAULT_ENGINE_TYPES)



def _selector_match(selector: dict, engine_tags: set) -> bool:
    if not selector:
        return True
    tags = selector.get("tags") if isinstance(selector, dict) else None
    if not isinstance(tags, list):
        return True
    groups = {}
    for tag in tags:
        if not isinstance(tag, str):
            continue
        _t = tag.strip().lower()
        if not _t:
            continue
        p, _, v = _t.partition(":")
        groups.setdefault(p, set()).add(f"{p}:{v}" if _t != p else _t)
    for _, wanted in groups.items():
        if not (wanted & {str(t or "").strip().lower() for t in (engine_tags or set())}):
            return False
    return True


def get_scene_engine_selector(scene_id: str, agent_type: str, repo_key: str = "",
                              user_id: int = 0, state_out: dict | None = None) -> dict | None:
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    except Exception as e:
        log.warning(f"get_scene_engine_selector: scene query failed: {e}")
        if state_out is not None:
            state_out["query_failed"] = True
            state_out["error"] = str(e)[:200]
        return None
    if not cfg or cfg.get("fallback"):
        return None
    for n in cfg.get("nodes") or []:
        if n.get("tag") == agent_type:
            sel = n.get("engine_selector")
            return sel if isinstance(sel, dict) and sel.get("tags") else None
    return None


def get_scene_strict_engine_binding(scene_id: str, agent_type: str, repo_key: str = "",
                                    user_id: int = 0) -> bool:
    if not scene_id:
        return False
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        cfg = get_pipeline_config(scene_id, repo_key=repo_key)
    except Exception as e:
        log.warning(f"get_scene_strict_engine_binding: scene query failed: {e}")
        cfg = None
    if cfg and not cfg.get("fallback"):
        for n in cfg.get("nodes") or []:
            if not isinstance(n, dict):
                continue
            if n.get("id") == agent_type or n.get("tag") == agent_type:
                return bool(n.get("strict_engine_binding"))
    if user_id:
        return _strict_binding_user_nodes(scene_id, agent_type, user_id)
    return False


def _strict_binding_user_nodes(scene_id: str, agent_type: str, user_id: int) -> bool:
    try:
        from src.domains.mgmt.pipeline_config import _query_user_market_scene_nodes
        from src.domains.runtime.public import node_matches_agent_role
        for n in (_query_user_market_scene_nodes(scene_id, user_id) or []):
            if isinstance(n, dict) and node_matches_agent_role(n, agent_type):
                return bool(n.get("strict_engine_binding"))
    except Exception as _e_strict:
        log.warning(f"engine_select: strict binding query failed for scene={scene_id} user={user_id}, fail-closed: {_e_strict}")
        return True
    return False


def _runtime_selector_matches(runtime_id: int, selector: dict) -> bool:
    try:
        db_, lock_ = _db()
        with lock_:
            c = db_.cursor()
            tags = load_engine_tags(c, int(runtime_id))
    except Exception as e:
        log.warning(f"private_repo_loop_allows: selector tag lookup failed "
                    f"runtime={runtime_id}: {e}")
        return False
    return _selector_match(selector, tags)


def _parse_pool_ids(raw) -> list[int]:
    import json as _json
    if not raw:
        return []
    try:
        values = _json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    out: list[int] = []
    for item in values or []:
        try:
            rid = int(item)
        except (TypeError, ValueError):
            continue
        if rid > 0 and rid not in out:
            out.append(rid)
    return out


def _parse_pool_selector(raw) -> dict | None:
    import json as _json
    if not raw:
        return None
    try:
        selector = _json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return None
    if isinstance(selector, dict) and (selector.get("tags") or []):
        return selector
    return None


def private_repo_loop_allows(member: dict, repo_key: str, *, scene_id: str = "",
                             agent_type: str = "", user_id: int = 0,
                             pool_engine_ids: str = "",
                             pool_selector: str = "") -> bool:
    try:
        rid = int((member or {}).get("runtime_id") or 0)
    except (TypeError, ValueError):
        rid = 0
    if rid <= 0:
        return False
    if scene_id and agent_type:
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_binding
            binding = get_scene_engine_binding(
                scene_id, agent_type, repo_key=repo_key, user_id=user_id) or {}
        except Exception as e:
            log.warning(f"private_repo_loop_allows: scene binding lookup failed "
                        f"scene={scene_id} agent={agent_type}: {e}")
            return False
        if binding.get("query_failed"):
            log.warning(f"private_repo_loop_allows: scene binding query failed "
                        f"scene={scene_id} agent={agent_type}: {binding.get('error') or ''}")
            return False
        status = str(binding.get("status") or "")
        if status == "bound":
            bound_ids = []
            for raw in binding.get("engine_ids") or []:
                try:
                    val = int(raw)
                except (TypeError, ValueError):
                    continue
                if val > 0:
                    bound_ids.append(val)
            if bound_ids:
                return rid in bound_ids
            bound_uids = [str(u or "").strip().lower()
                          for u in (binding.get("engine_uids") or [])
                          if str(u or "").strip()]
            if bound_uids:
                try:
                    members = _engines_by_uids(
                        bound_uids, _norm_repo(repo_key), load_engine_selection())
                except Exception as e:
                    log.warning(f"private_repo_loop_allows: bound uid resolve failed "
                                f"scene={scene_id} agent={agent_type}: {e}")
                    return False
                return rid in {int(m.get("runtime_id") or 0) for m in members}
            return False
        _sel_state: dict = {}
        try:
            selector = get_scene_engine_selector(
                scene_id, agent_type, repo_key=repo_key, user_id=user_id,
                state_out=_sel_state)
        except Exception as e:
            log.warning(f"private_repo_loop_allows: scene selector lookup failed "
                        f"scene={scene_id} agent={agent_type}: {e}")
            return False
        if _sel_state.get("query_failed"):
            return False
        if selector and (selector.get("tags") or []):
            return _runtime_selector_matches(rid, selector)
        return False
    bound_ids = _parse_pool_ids(pool_engine_ids)
    if bound_ids:
        return rid in bound_ids
    selector = _parse_pool_selector(pool_selector)
    if selector:
        return _runtime_selector_matches(rid, selector)
    return False


def get_scene_engine_uids(scene_id: str, agent_type: str, repo_key: str = "",
                          user_id: int = 0) -> list:
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        return get_scene_engine_binding(scene_id, agent_type,
                                        repo_key=repo_key, user_id=user_id).get("engine_uids") or []
    except Exception as e:
        log.warning(f"get_scene_engine_uids: scene query failed: {e}")
        return []


def resolve_redispatch_pool(*, scene_authoritative: bool, scene_engine_ids,
                            scene_selector: dict | None,
                            scene_engine_uids=None,
                            snapshot_engine_ids: str = "",
                            snapshot_engine_uids: str = "",
                            snapshot_selector: str = "") -> tuple:
    import json as _json
    _uids_json = ""
    if scene_engine_uids:
        _uids_json = _json.dumps(
            [str(u or "").strip().lower() for u in scene_engine_uids if str(u or "").strip()])
    if scene_authoritative:
        if scene_selector and (scene_selector.get("tags") or []):
            return "", "", _json.dumps(scene_selector, ensure_ascii=False)
        if scene_engine_ids is None:
            return None, "", ""
        return (scene_engine_ids or ""), _uids_json, ""
    ids = (snapshot_engine_ids or "").strip()
    if ids and ids != "[]":
        return snapshot_engine_ids, "", ""
    uids = (snapshot_engine_uids or "").strip()
    if uids and uids != "[]":
        return "", uids, ""
    return (snapshot_engine_ids or ""), "", (snapshot_selector or "")


def _all_engines_snapshot() -> list:
    db, lock = _db()
    _cols_joined = (
        "r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, "
        "r.last_seen_at, COALESCE(r.scope,'global'), COALESCE(r.owner_id,''), "
        "COALESCE(r.role_tags,''), COALESCE(rc.scope,''), COALESCE(rc.owner_id,'')")
    _cols_plain = (
        "r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, "
        "r.last_seen_at, COALESCE(r.scope,'global'), COALESCE(r.owner_id,''), "
        "COALESCE(r.role_tags,'')")
    _join = (" FROM agent_runtimes r LEFT JOIN runtime_credentials rc "
             "ON rc.id=r.credential_id ORDER BY r.id")
    # 逐级降级：凭据联表 + 广播开关 → 缺 broadcast_enabled 列时补空（fail-open）→
    # 缺 runtime_credentials 时退回镜像列。任一缺列都不得把候选集退化成空。
    _attempts = (
        (_cols_joined + ", COALESCE(r.broadcast_enabled,'')" + _join, ()),
        (_cols_joined + _join, ("",)),
        (_cols_plain + " FROM agent_runtimes r ORDER BY r.id", ("", "", "")),
    )
    with lock:
        c = db.cursor()
        rows = None
        for _select, _pad in _attempts:
            try:
                c.execute("SELECT " + _select)
                rows = [tuple(r) + _pad for r in c.fetchall()]
                break
            except Exception as e:
                log.warning(f"_all_engines_snapshot query degraded ({e}), retrying fallback")
        if rows is None:
            return []
    out = [{"runtime_id": r[0], "name": r[1] or "", "status": r[2] or "offline",
            "healthy": bool(r[3]), "installed": bool(r[4]), "credential_id": r[5] or 0,
            "last_seen_at": r[6] or "", "scope": (r[10] or r[7] or "global"),
            "owner_id": (r[11] or r[8] or ""),
            "role_tags": r[9] or "", "broadcast_enabled": r[12]} for r in rows]
    # 开关开启后本机直连行（credential_id=0）不进入任何候选底表——
    # 场景引擎候选、命中预览、派发池都以本快照为底，此处分层过滤后下游零本机引擎。
    # 判定在列表外取一次，避免逐成员重复读配置文件（快照是列表/派发热路径）。
    if disable_recognize_local_engine():
        out = [m for m in out if not is_local_direct_member(m)]
    return out


def _repo_scope_names(credential_id: int, owner_id: str,
                      cache: dict | None = None) -> set:
    from src.domains.runtime.public import credential_repo_set_with_primary
    return credential_repo_set_with_primary(credential_id, owner_id, cache=cache,
                                            log_tag="engine_select")


def _selector_scope_blocks(m: dict, repo_key: str = "", user_id: int = 0,
                           repo_sets: dict | None = None) -> bool:
    if (m.get("credential_id") or 0) == 0:
        return False
    scope = (m.get("scope") or "global").strip().lower()
    if scope == "global":
        return False
    owner = str(m.get("owner_id") or "").strip()
    if scope == "user":
        return True
    if scope == "repo":
        if not repo_key:
            return False
        own = _repo_scope_names(m.get("credential_id"), owner, repo_sets)
        from src.domains.runtime.public import repo_set_excludes
        return repo_set_excludes(own, _fold_repo(repo_key))
    return False


def selector_candidate_engines(selector: dict, agent_type: str,
                               repo_key: str = "", user_id: int = 0,
                               repo_sets: dict | None = None, *,
                               scene_id: str = "",
                               enforce_loop: bool = False) -> tuple:
    from src.domains.runtime.engine.health import (
        RUNTIME_STATUS_UPGRADING as _UPGRADING,
        upgrading_claim_block_reason as _upgrading_block_reason,
    )
    members = _all_engines_snapshot()
    if not selector or not (selector.get("tags") or []):
        return [], []
    if repo_sets is None:
        repo_sets = {}
    if repo_key:
        for m in members:
            if (m.get("credential_id") or 0) and (m.get("scope") or "").strip().lower() == "repo":
                _repo_scope_names(m.get("credential_id"), m.get("owner_id"), repo_sets)
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    _priv_allowed_ids: set[int] = set()
    if _private_repo:
        _priv_allowed, _, _ = private_repo_guard(
            members, repo_key, user_id=user_id, repo_sets=repo_sets,
            enforce_loop=enforce_loop, scene_id=scene_id, agent_type=agent_type)
        _priv_allowed_ids = {m["runtime_id"] for m in _priv_allowed}
    db, lock = _db()
    matched, dropped = [], []
    with lock:
        c = db.cursor()
        for m in members:
            rid = m["runtime_id"]
            tags = load_engine_tags(c, rid)
            if not _selector_match(selector, tags):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "selector"})
                _record_broadcast_drop("selector")
                continue
            if _private_repo and rid not in _priv_allowed_ids:
                dropped.append({"runtime_id": rid, "name": m["name"],
                                "reason": REASON_PRIVATE_REPO_PUBLIC_WORKER})
                continue
            if is_agent_role(agent_type) and not engine_allows_role(rid, agent_type):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "role"})
                _record_broadcast_drop("role")
                continue
            if not _broadcast_on_member(m):
                dropped.append({"runtime_id": rid, "name": m["name"],
                                "reason": "broadcast_disabled"})
                _record_broadcast_drop("broadcast_disabled")
                continue
            if not _health_ok(m):
                _upg_reason = _upgrading_block_reason(
                    m.get("status"), m.get("last_seen_at"),
                    stale_seconds=_RUNTIME_STALE_SECONDS)
                if _upg_reason == _UPGRADING:
                    why = "upgrading"
                else:
                    why = "offline" if (m.get("status") or "") != "online" else "stale"
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": why})
                _record_broadcast_drop(why)
                continue
            if not _private_repo and _selector_scope_blocks(m, repo_key=repo_key, user_id=user_id,
                                      repo_sets=repo_sets):
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "scope"})
                _record_broadcast_drop("scope")
                continue
            if agent_type and agent_type not in tags and "all" not in tags:
                dropped.append({"runtime_id": rid, "name": m["name"], "reason": "capability"})
                _record_broadcast_drop("capability")
                continue
            matched.append(m)
            _record_broadcast_admit()
    return matched, dropped


def selector_enqueue_failure_reason(selector: dict, agent_type: str,
                                    repo_key: str = "", user_id: int = 0,
                                    repo_sets: dict | None = None, *,
                                    scene_id: str = "",
                                    enforce_loop: bool = False) -> str:
    matched, dropped = selector_candidate_engines(selector, agent_type,
                                                  repo_key=repo_key, user_id=user_id,
                                                  repo_sets=repo_sets, scene_id=scene_id,
                                                  enforce_loop=enforce_loop)
    if matched:
        return ""
    tags = ", ".join(str(t) for t in ((selector or {}).get("tags") or []))
    if repo_key and repo_is_private(repo_key):
        _priv_reason = private_repo_dropped_reason(dropped)
        if _priv_reason == REASON_PRIVATE_REPO_PUBLIC_WORKER:
            return (f"私有仓库禁止派发到公共 worker（reason_code={REASON_PRIVATE_REPO_PUBLIC_WORKER}，"
                    f"tags=[{tags}]）：仅允许 Loop 绑定的专属 workagent 执行，禁止降级公共 worker")
        if _priv_reason == REASON_PRIVATE_REPO_UNAVAILABLE:
            if any(d.get("reason") in ("offline", "stale") for d in dropped):
                return (f"命中标签 [{tags}] 的专属引擎当前均不在线，可能正在重启——任务暂不入队，"
                        f"稍后 redispatch 重试（Issue #1208，"
                        f"reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}）")
            return (f"私有仓库 Loop 绑定的专属 workagent 不可用"
                    f"（reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}，tags=[{tags}]）："
                    f"请检查专属引擎状态与能力标签配置")
        return (f"私有仓库未绑定 Loop 专属 workagent（reason_code={REASON_PRIVATE_REPO_UNBOUND}，"
                f"tags=[{tags}]）：禁止降级公共 worker")
    if any(d.get("reason") in ("offline", "stale", "upgrading") for d in dropped):
        return (f"命中标签 [{tags}] 的引擎当前均不在线，可能正在重启——任务暂不入队，"
                f"稍后 redispatch 重试（Issue #1208）")
    if any(d.get("reason") == "broadcast_disabled" for d in dropped):
        return (f"命中标签 [{tags}] 的引擎均已关闭广播（broadcast_enabled=0），"
                f"不可参与派发；请打开引擎广播开关或调整标签配置")
    return (f"无引擎满足标签 [{tags}]——请检查场景引擎配置（去场景编辑中调整标签，"
            f"Issue #1208）")


def validate_selector_tags(tags, scene_values=None) -> str:
    if not tags:
        return ""
    if not isinstance(tags, list):
        return "engine_selector.tags 必须为字符串数组"
    scope_domain = ["global", "user", "repo"]
    engine_domain = known_engine_types()
    if not scene_values:
        scene_values = ["default"]
    for t in tags:
        if not isinstance(t, str):
            return f"标签 {t!r} 非字符串"
        _t = t.strip()
        if ":" not in _t:
            return f"标签格式错误：{_t!r}（应为 前缀:值 形态，如 scope:repo）"
        if _t != _t.lower() or any(ch.isspace() for ch in _t) or not _t.split(":", 1)[1].strip():
            return (f"标签格式错误：{_t!r}（需全小写、不含空格、冒号后值非空）")
        p, _, v = _t.partition(":")
        v = v.strip()
        if p == "scope":
            if v not in scope_domain:
                return f"scope 值域外：{v}（合法值：{'/'.join(scope_domain)}）"
        elif p == "engine":
            if v not in engine_domain:
                return f"engine 值域外：{v}（合法值：{'/'.join(engine_domain)}）"
        elif p == "scene":
            if v not in [str(x).strip().lower() for x in scene_values]:
                return f"scene 值域外：{v}（合法值：{'/'.join(scene_values)}，动态取自场景市场活跃行）"
        else:
            if p == "label":
                return "label: 维度排期中（Issue #1208 D20），本期不可用"
            return (f"未实现的维度：{p}:（本期仅支持 engine:/scope:/scene:，"
                    f"自定义标签维度未开放）")
    return ""


def is_agent_role(tag: str) -> bool:
    return (tag or "").strip().lower() in KNOWN_AGENT_ROLES

def engine_role_tags(engine_name: str, role_tags_json: str = "") -> list | None:
    raw = (role_tags_json or "").strip()
    if raw:
        try:
            tags = json.loads(raw)
            if isinstance(tags, list):
                tags = [str(t).strip().lower() for t in tags if str(t).strip()]
                if tags:
                    return tags
        except Exception:
            pass
    name = (engine_name or "").strip().lower()
    return _DEFAULT_ENGINE_ROLE_TAGS.get(name)

def engine_capability_tags(runtime_id: int) -> list:
    rid = runtime_id or 0
    if not rid:
        return []
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return []
    try:
        db, lock = _db()
        with lock:
            c = db.cursor()
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
            return [str(r[0] or "").strip().lower() for r in c.fetchall() if str(r[0] or "").strip()]
    except Exception:
        return []


def engine_allows_role(runtime_id: int, agent_type: str) -> bool:
    at = (agent_type or "").strip().lower()
    if not at:
        return True
    tags = engine_capability_tags(runtime_id)
    return at in tags or "all" in tags


def broadcast_claim_role_runtime_ids(agent_type: str, repo_key: str = "",
                                     user_id: int = 0) -> list[int]:
    """可认领该角色的在线广播候选引擎 runtime id（未绑定节点解析目标集用）。

    非已知角色 / 空角色返回 []（自定义路由 tag 不是角色，不做角色过滤）。
    查询异常由 ``_all_engines_snapshot`` 降级为空快照。

    Issue #6913：候选必须与派发/认领同尺——健康不足（``_health_ok``：离线/心跳过期/
    不健康）或关闭广播（``_broadcast_on_member``）的引擎认领不到本任务的池分支，
    不能被算进「该节点的目标引擎」，否则它们的缺失会让未装载信号永久为真。
    候选再按 claim 的 scope 隔离同尺过滤（``_selector_scope_blocks``）——跨仓库/
    跨用户的同角色引擎同样认领不到本仓任务。
    """
    at = (agent_type or "").strip().lower()
    if not at or not is_agent_role(at):
        return []
    out = []
    for m in _all_engines_snapshot():
        rid = m.get("runtime_id") or 0
        if not _health_ok(m):
            continue
        if not _broadcast_on_member(m):
            continue
        if _selector_scope_blocks(m, repo_key=repo_key, user_id=user_id):
            continue
        if engine_allows_role(rid, at):
            out.append(int(rid))
    return out


def _member_role_tags(m: dict) -> list:
    return engine_capability_tags(m.get("runtime_id") or 0)

def _filter_by_role(members: list[dict], agent_type: str) -> list[dict]:
    at = (agent_type or "").strip().lower()
    if not at or not members:
        return members
    return [m for m in members if engine_allows_role(m.get("runtime_id") or 0, at)]

def _role_no_candidates_detail(members: list[dict], agent_type: str) -> str:
    at = (agent_type or "").strip().lower()
    parts = []
    for m in members:
        roles = _member_role_tags(m)
        parts.append(f"{m.get('name') or '?'}(id={m.get('runtime_id')}):{','.join(roles) or 'none'}")
    return (f"no engine matches agent_type '{at}' by engine_capabilities "
            f"(available engines: {'; '.join(parts) or 'none'})")

def _log_role_no_candidates(stage: str, repo_key: str, agent_type: str, scene_id: str,
                            members: list[dict]) -> None:
    detail = _role_no_candidates_detail(members, agent_type)
    _decision_log(stage, repo_key=repo_key, agent_type=agent_type, scene_id=scene_id,
                  result="role_no_candidates", detail=detail)
    log.error(f"engine_select[{stage}]: {detail}")

_DEFAULT_CFG = {
    "enabled": True,
    "scopes": ["repo", "global", "local"],
    "rule": "order",
    "filters": {"only_online": True, "only_healthy": True, "only_installed": True},
    "local_priority": _PRIO_LOCAL,
    "strict_scene_engines": True,
}

_SELECTION_CACHE: dict = {"key": None, "cfg": None}
_SELECTION_CACHE_LOCK = threading.Lock()


def _selection_cache_key():
    try:
        st = os.stat(_ENGINE_SELECTION_PATH)
        return (_ENGINE_SELECTION_PATH, st.st_mtime_ns, st.st_size)
    except OSError:
        return (_ENGINE_SELECTION_PATH, None, None)


def load_engine_selection() -> dict:
    key = _selection_cache_key()
    with _SELECTION_CACHE_LOCK:
        if _SELECTION_CACHE["key"] == key and _SELECTION_CACHE["cfg"] is not None:
            return dict(_SELECTION_CACHE["cfg"])
    cfg = dict(_DEFAULT_CFG)
    try:
        if key[1] is not None:
            with open(_ENGINE_SELECTION_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
    except Exception as e:
        log.warning(f"load_engine_selection failed: {e}")
        cfg = dict(_DEFAULT_CFG)
    with _SELECTION_CACHE_LOCK:
        _SELECTION_CACHE["key"] = key
        _SELECTION_CACHE["cfg"] = dict(cfg)
    return dict(cfg)

_DISABLE_LOCAL_ENV = "GRAPE_DISABLE_LOCAL_ENGINE"
_TRUTHY_FLAGS = {"1", "true", "on", "yes", "y"}


def _flag_true(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    return str(value if value is not None else "").strip().lower() in _TRUTHY_FLAGS


def disable_recognize_local_engine(cfg: dict | None = None) -> bool:
    if _flag_true(os.environ.get(_DISABLE_LOCAL_ENV)):
        return True
    mode = (os.environ.get("GRAPE_MODE", "") or "").strip().lower()
    env_name = (os.environ.get("GRAPE_ENV", "") or "").strip().lower()
    provider_mode = (os.environ.get("GRAPE_PROVIDER_MODE", "") or "").strip().lower()
    if (mode == "cluster" or env_name in ("prod", "production")
            or provider_mode == "remote"):
        return True
    if cfg is None:
        cfg = load_engine_selection()
    return _flag_true((cfg or {}).get("disable_recognize_local_engine", False))


def local_engine_recognition_enabled(cfg: dict | None = None) -> bool:
    return not disable_recognize_local_engine(cfg)


def is_local_direct_credential(credential_id) -> bool:
    return (credential_id or 0) == 0


def is_local_direct_member(m: dict) -> bool:
    return is_local_direct_credential(m.get("credential_id"))


def hide_local_engine(m: dict, cfg: dict | None = None) -> bool:
    return is_local_direct_member(m) and disable_recognize_local_engine(cfg)


def _norm_repo(repo_key: str) -> str:
    from src.kernel.repo_key import from_repo_key
    return (from_repo_key(repo_key or "") or "").strip()


def _fold_repo(repo_key: str) -> str:
    return repo_key_claim_fold(_norm_repo(repo_key))


def engine_name(runtime_id: int) -> str:
    if not runtime_id:
        return ""
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            c.execute("SELECT name FROM agent_runtimes WHERE id=?", (runtime_id,))
            row = c.fetchone()
        except Exception:
            return ""
    return row[0] or "" if row else ""

def _db():
    from src.kernel import db_registry
    if db_registry.uses_own_dsn("runtime"):
        conn = db_registry.domain_db("runtime")
        if conn is not None:
            return conn, db_registry.domain_lock("runtime")
    from src.kernel.session_manager import db, db_lock
    return db, db_lock

def _member_scope(m: dict, repo: str, repo_sets: dict | None = None) -> str:
    cid = m.get("credential_id") or 0
    if cid == 0:
        return "local"
    if (m.get("scope") or "").strip().lower() == "repo":
        current = _fold_repo(repo)
        if current and current in _repo_scope_names(cid, m.get("owner_id"), repo_sets):
            return "repo"
    return "global"

def _health_ok(m: dict) -> bool:
    from src.domains.runtime.engine.health import engine_claimable_ok
    return engine_claimable_ok(
        m.get("credential_id") or 0,
        m.get("status"),
        m.get("healthy"),
        m.get("installed"),
        m.get("last_seen_at"),
        stale_seconds=_RUNTIME_STALE_SECONDS,
    )


def _broadcast_on_member(m: dict) -> bool:
    from src.domains.runtime.engine.service import _broadcast_enabled_value
    return _broadcast_enabled_value(m.get("broadcast_enabled"))


def _split_broadcast_members(members: list) -> tuple[list, list]:
    _on = [m for m in members if _broadcast_on_member(m)]
    _off = [m for m in members if not _broadcast_on_member(m)]
    return _on, _off


def _directed_broadcast_off_id(off: list) -> int:
    return int(min(off, key=lambda m: int(m["runtime_id"]))["runtime_id"])


def _backend_claimable_map(runtime_ids: list) -> dict | None:
    ids = sorted({int(r) for r in runtime_ids if r})
    if not ids:
        return {}
    db, lock = _db()
    try:
        with lock:
            c = db.cursor()
            ph = ",".join("?" * len(ids))
            c.execute(
                "SELECT id, COALESCE(backend_status,''), COALESCE(circuit_open_until,''), "
                "COALESCE(circuit_half_open,0), COALESCE(session_circuit_until,''), "
                "COALESCE(session_circuit_half_open,0), COALESCE(llm_provider_ok,1), "
                "(SELECT COUNT(*) FROM agent_tasks t WHERE t.runtime_id=agent_runtimes.id "
                " AND t.status IN ('dispatched','running')) "
                "FROM agent_runtimes "
                f"WHERE id IN ({ph})", tuple(ids))
            rows = c.fetchall()
    except Exception as e:
        log.debug(f"_backend_claimable_map failed (fail-open): {e}")
        return None
    from src.domains.runtime.engine.backend_health import claim_eligible
    from src.domains.runtime.engine.session_guard import session_eligible
    now = _time.time()
    return {
        int(r[0]): (claim_eligible(r[1], r[2], r[3], now)
                    and session_eligible(r[4], r[5], r[6], now, active=r[7]))
        for r in rows
    }


def _backend_claimable(members: list[dict]) -> dict | None:
    return _backend_claimable_map([m.get("runtime_id") for m in members])


def _backend_blocked(m: dict, claimable: dict | None) -> bool:
    if claimable is None:
        return False
    _rid = m.get("runtime_id")
    if not _rid:
        return False
    return claimable.get(int(_rid)) is False


def _apply_filters(members: list[dict], cfg: dict) -> list[dict]:
    f = cfg.get("filters") or {}
    _claimable = _backend_claimable(members)
    out = []
    for m in members:
        if hide_local_engine(m, cfg):
            continue
        if not m.get("enabled", True):
            continue
        if _backend_blocked(m, _claimable):
            continue
        if f.get("only_installed") and not m.get("installed"):
            continue
        if f.get("only_healthy") and not m.get("healthy"):
            continue
        if f.get("only_online") and not _health_ok(m):
            continue
        if (m.get("credential_id") or 0) == 0:
            from src.domains.mgmt.public import is_known_engine_name
            if not is_known_engine_name(m.get("name") or ""):
                continue
        out.append(m)
    if len(out) > 1:
        deduped = dedupe_engines(out)
        if len(deduped) != len(out):
            log.info(f"_apply_filters: dedupe engines by unique key, merged {len(out) - len(deduped)} duplicate(s)")
        return deduped
    return out

def engine_unique_key(m: dict) -> str:
    cid = m.get("credential_id") or 0
    scope = (m.get("scope") or "global").strip().lower()
    name = (m.get("name") or "").strip()
    if cid == 0:
        _hn = (m.get("host_name") or "").strip()
        if _hn:
            return f"local:{name.lower()}@{_hn}"
        return f"local:{name.lower()}"
    try:
        from src.domains.runtime.engine.instances import instance_name
        ins = instance_name(name, m.get("device_name") or "", cid)
    except Exception:
        ins = f"{name.lower()}-cred{cid}"
    return f"{scope}:{ins.lower()}"

def dedupe_engines(members: list[dict]) -> list[dict]:
    seen: set = set()
    out: list[dict] = []
    for m in members:
        if not isinstance(m, dict):
            out.append(m)
            continue
        key = engine_unique_key(m)
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return out

def _repo_user_id(repo_key: str, issue_creator: str = "") -> int:
    if not repo_key:
        return 0
    repo = _norm_repo(repo_key)
    try:
        from src.domains.mgmt import public as _mgmt_public

        if issue_creator:
            if not issue_creator.strip():
                return 0
            from src.kernel.repo_key import parse_repo_key
            from src.domains.mgmt.public import resolve_user_id_by_platform_login
            _provider, _, _ = parse_repo_key(repo_key)
            _uid = resolve_user_id_by_platform_login(_provider, issue_creator)
            if _uid:
                return _uid
            from src.kernel.repo_key import um_column_for_repo
            _uid = _mgmt_public.mapping_user_id_by_column(
                um_column_for_repo(repo_key), issue_creator)
            if _uid:
                return _uid
            _uid = _mgmt_public.account_id_by_platform_login(_provider, issue_creator)
            if _uid:
                return _uid
            _uid = _mgmt_public.external_user_id(_provider, issue_creator)
            if _uid is not None:
                return _uid
            _uid = _mgmt_public.repo_user_id_by_platform_login(
                _provider, issue_creator, repo, f"{_provider}:{repo}")
            if _uid:
                return _uid
            _uid = _mgmt_public.resolve_user_id_by_pat_login(_provider, issue_creator)
            return _uid or 0
        _uid = _mgmt_public.first_join_user_id_by_repo(repo, f"gitcode:{repo}")
        return _uid if _uid is not None else 0
    except Exception:
        return 0

def _engine_scope_info(runtime_id: int) -> tuple[str, str, int]:
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            c.execute(
                "SELECT r.scope, r.owner_id, r.credential_id, COALESCE(rc.scope,''), COALESCE(rc.owner_id,'') "
                "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id WHERE r.id=?",
                (runtime_id,))
            row = c.fetchone()
        except Exception:
            return "global", "", 0
    if not row:
        return "global", "", 0
    _cid = int(row[2] or 0)
    if _cid == 0:
        return "local", "", 0
    return row[3] or row[0] or "global", row[4] or row[1] or "", _cid

def _default_priority(runtime_id: int, repo: str, cfg: dict,
                      repo_sets: dict | None = None) -> int:
    scope, owner_id, credential_id = _engine_scope_info(runtime_id)
    if scope == "repo":
        _current = _fold_repo(repo)
        if _current and _current in _repo_scope_names(credential_id, owner_id, repo_sets):
            return _PRIO_REPO
    return int(cfg.get("local_priority", _PRIO_LOCAL)) if scope == "local" else _PRIO_GLOBAL

def _fetch_engine_rows(select_template: str, params: tuple, caller: str) -> list:
    db, lock = _db()
    with lock:
        c = db.cursor()
        try:
            c.execute(select_template.format(bc="COALESCE(r.broadcast_enabled, 1)"), params)
            return c.fetchall()
        except Exception:
            try:
                c.execute(select_template.format(bc="1"), params)
                return c.fetchall()
            except Exception as e:
                log.warning(f"{caller} failed: {e}")
                return []


def _engines_by_ids(engine_ids: list[int], repo: str, cfg: dict,
                    repo_sets: dict | None = None) -> list[dict]:
    if not engine_ids:
        return []
    placeholders = ",".join("?" * len(engine_ids))
    rows = _fetch_engine_rows(
        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
        " r.scope, r.owner_id, "
        " COALESCE(rc.device_name, ''), COALESCE(rc.owner_name, ''), "
        " {bc}, COALESCE(rc.scope, ''), COALESCE(rc.owner_id, '') "
        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
        f"WHERE r.id IN ({placeholders})",
        tuple(engine_ids),
        "_engines_by_ids")
    members = []
    _hide_local = disable_recognize_local_engine(cfg)
    _repo_sets: dict = {} if repo_sets is None else repo_sets
    for r in rows:
        rid = r[0]
        if _hide_local and is_local_direct_credential(r[5]):
            continue
        members.append({
            "runtime_id": rid, "name": r[1] or "", "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "scope": r[12] or r[7] or "global", "owner_id": r[13] or r[8] or "",
            "device_name": r[9] or "",
            "owner_name": r[10] or "", "priority": _default_priority(rid, repo, cfg, _repo_sets),
            "broadcast_enabled": r[11] if len(r) > 11 else 1,
        })
    return members


def _engines_by_uids(engine_uids: list, repo: str, cfg: dict | None = None) -> list[dict]:
    if not engine_uids:
        return []
    norm = [str(u or "").strip().lower() for u in engine_uids if str(u or "").strip()]
    if not norm:
        return []
    placeholders = ",".join("?" * len(norm))
    rows = _fetch_engine_rows(
        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
        " r.scope, r.owner_id, LOWER(r.engine_uid), "
        " COALESCE(rc.device_name, ''), COALESCE(rc.owner_name, ''), COALESCE(r.role_tags, ''), "
        " {bc}, COALESCE(rc.scope, ''), COALESCE(rc.owner_id, '') "
        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id = r.credential_id "
        f"WHERE LOWER(r.engine_uid) IN ({placeholders})",
        tuple(norm),
        "_engines_by_uids")
    members = []
    _hide_local = disable_recognize_local_engine(cfg)
    for r in rows:
        if _hide_local and is_local_direct_credential(r[5]):
            continue
        members.append({
            "runtime_id": r[0], "name": r[1] or "", "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "scope": r[14] or r[7] or "global", "owner_id": r[15] or r[8] or "",
            "engine_uid": r[9] or "",
            "device_name": r[10] or "",
            "owner_name": r[11] or "", "priority": 0, "role_tags": r[12] or "",
            "broadcast_enabled": r[13] if len(r) > 13 else 1,
        })
    return members


def resolve_engine_uids_to_ids(engine_uids: list, repo_key: str = "",
                               healthy_only: bool = True) -> str:
    if not engine_uids:
        return ""
    members = _engines_by_uids(engine_uids, repo_key)
    if healthy_only:
        members = [m for m in members if _health_ok(m)]
    if not members:
        return ""
    import json as _json
    return _json.dumps([m["runtime_id"] for m in members])


def _filter_by_tags(members: list[dict], agent_type: str) -> list[dict]:
    if not agent_type or not members:
        return members
    db, lock = _db()
    result = []
    with lock:
        c = db.cursor()
        for m in members:
            rid = m.get("runtime_id")
            if not rid:
                continue
            c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
            tags = [r[0] for r in c.fetchall()]
            if agent_type in tags or "all" in tags:
                result.append(m)
    return result

def _filter_by_health(members: list[dict]) -> list[dict]:
    try:
        from src.domains.runtime.engine.health_scorer import filter_healthy
        rids = [m["runtime_id"] for m in members if m.get("runtime_id")]
        healthy_rids = set(filter_healthy(rids))
        return [m for m in members if m.get("runtime_id") in healthy_rids]
    except Exception as e:
        log.warning(f"_filter_by_health failed, skipping health filter: {e}")
        return members

def _filter_by_device_capacity(members: list[dict], decision_out: dict | None = None) -> list[dict]:
    if not members:
        return members
    try:
        from src.domains.runtime.public import (
            capacity_device_key, device_capacity_snapshot, log_device_capacity_skip)
        snapshot = device_capacity_snapshot()
    except Exception as e:
        log.debug(f"_filter_by_device_capacity unavailable: {e}")
        return members
    if not snapshot:
        return members
    allowed = []
    skipped = {}
    for member in members:
        key = capacity_device_key(member.get("device_name"), member.get("credential_id"))
        info = snapshot.get(key)
        if info is None or info.get("capacity_ok", True):
            allowed.append(member)
        else:
            skipped[key] = info
    if skipped:
        if decision_out is not None:
            decision_out["capacity_skipped_devices"] = sorted(skipped)
        for key, info in skipped.items():
            log_device_capacity_skip(key, info, "engine_select")
    return allowed

def _tmp_headroom_guard_on() -> bool:
    return (os.environ.get("DISPATCH_TMP_HEADROOM_GUARD", "on") or "on").strip().lower() != "off"


def _tmp_headroom_max_ratio() -> float:
    try:
        return float(os.environ.get("DISPATCH_TMP_MAX_USED_RATIO", "0.9"))
    except (TypeError, ValueError):
        return 0.9


def _tmp_reading_stale_seconds() -> float:
    try:
        v = float(os.environ.get("GRAPE_NODE_TMP_STALE_SECONDS", "3600") or 3600)
        return v if v > 0 else 3600.0
    except (TypeError, ValueError):
        return 3600.0


def _tmp_reading_age(last_seen_at) -> float | None:
    raw = str(last_seen_at or "").strip().replace("Z", "+00:00")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _tmp_reading_is_stale(last_seen_at) -> bool:
    age = _tmp_reading_age(last_seen_at)
    return age is None or age > _tmp_reading_stale_seconds()


_TMP_WARN_WINDOW_SECONDS = 300.0
_TMP_WARN_STATE_MAX = 4096
_tmp_warn_lock = threading.Lock()
_tmp_warn_state: dict[tuple, tuple[float, int]] = {}


def _tmp_warn_should_emit(key: tuple) -> tuple[bool, int]:
    now = _time.monotonic()
    with _tmp_warn_lock:
        prev = _tmp_warn_state.get(key)
        if prev is None or (now - prev[0]) >= _TMP_WARN_WINDOW_SECONDS:
            count = (prev[1] if prev else 0) + 1
            if prev is None and len(_tmp_warn_state) >= _TMP_WARN_STATE_MAX:
                del _tmp_warn_state[next(iter(_tmp_warn_state))]
            _tmp_warn_state[key] = (now, 0)
            return True, count
        _tmp_warn_state[key] = (prev[0], prev[1] + 1)
        return False, prev[1] + 1


def _tmp_warn(reason: str, member: dict, credential_id: int, ratio: float,
              threshold: float, last_seen_at: str) -> None:
    runtime_id = member.get("runtime_id")
    emit, count = _tmp_warn_should_emit((runtime_id, reason))
    if not emit:
        return
    suffix = f" (x{count})" if count > 1 else ""
    if reason == "tmp_high":
        log.warning(
            f"engine_select: skip runtime {runtime_id} "
            f"(tmp usage {ratio:.1%} >= {threshold:.0%}, "
            f"available <{max(1 - threshold, 0.0):.0%}) "
            f"for dispatch; reason=tmp_high credential_id={credential_id} "
            f"last_seen_at={last_seen_at or '-'}{suffix} (Issue #4445/#6685)")
    else:
        log.warning(
            f"engine_select: pass stale runtime {runtime_id} "
            f"(tmp usage {ratio:.1%}, last_seen_at={last_seen_at or '-'} older than "
            f"{_tmp_reading_stale_seconds():.0f}s), fail-open; reason=tmp_stale "
            f"credential_id={credential_id}{suffix} (Issue #6685)")


def _tmp_used_ratios_by_credential(credential_ids: list[int]) -> dict | None:
    ids = sorted({int(c) for c in credential_ids if c and int(c) > 0})
    if not ids:
        return {}
    db, lock = _db()
    try:
        with lock:
            c = db.cursor()
            ph = ",".join("?" * len(ids))
            c.execute(
                f"SELECT id, tmp_percent, last_seen_at FROM runtime_credentials "
                f"WHERE id IN ({ph})", ids)
            rows = c.fetchall()
        out = {}
        for row in rows or []:
            try:
                if row[1] is None:
                    continue
                last_seen = str(row[2] or "") if len(row) > 2 else ""
                out[int(row[0])] = {
                    "ratio": float(row[1]) / 100.0,
                    "last_seen_at": last_seen,
                    "stale": _tmp_reading_is_stale(last_seen),
                }
            except (TypeError, ValueError, IndexError):
                continue
        return out
    except Exception as e:
        log.debug(f"_tmp_used_ratios_by_credential skipped: {e}")
        return None


def _tmp_ratio_row(value) -> tuple[float | None, bool, str]:
    if isinstance(value, dict):
        try:
            ratio = None if value.get("ratio") is None else float(value.get("ratio"))
        except (TypeError, ValueError):
            ratio = None
        return ratio, bool(value.get("stale")), str(value.get("last_seen_at") or "")
    try:
        return (float(value) if value is not None else None), False, ""
    except (TypeError, ValueError):
        return None, False, ""


def _filter_by_tmp_headroom(members: list[dict], ratios: dict | None = None,
                            blocked: list | None = None) -> list[dict]:
    if not _tmp_headroom_guard_on() or not members:
        return members
    if ratios is None:
        ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in members])
    if ratios is None:
        return members
    threshold = _tmp_headroom_max_ratio()
    kept = []
    for m in members:
        cid = int(m.get("credential_id") or 0)
        ratio, stale, last_seen = _tmp_ratio_row(ratios.get(cid))
        if ratio is None:
            kept.append(m)
            continue
        if stale:
            _tmp_warn("tmp_stale", m, cid, ratio, threshold, last_seen)
            kept.append(m)
            continue
        if ratio >= threshold:
            _tmp_warn("tmp_high", m, cid, ratio, threshold, last_seen)
            if blocked is not None:
                blocked.append((m.get("runtime_id"), float(ratio), float(threshold)))
            continue
        kept.append(m)
    return kept


class _RotationSeq:

    __slots__ = ("_lock", "_next")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 0

    def advance(self) -> int:
        with self._lock:
            seq = self._next
            self._next += 1
            return seq

    def peek(self) -> int:
        with self._lock:
            return self._next

_ROTATION_POOL_MAX_BUCKETS = 4096

class _RotationPool:

    __slots__ = ("_lock", "_seqs")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seqs: dict[tuple, _RotationSeq] = {}

    def _get(self, key: tuple) -> _RotationSeq:
        with self._lock:
            seq = self._seqs.get(key)
            if seq is None:
                if len(self._seqs) >= _ROTATION_POOL_MAX_BUCKETS:
                    oldest = next(iter(self._seqs))
                    del self._seqs[oldest]
                seq = _RotationSeq()
                self._seqs[key] = seq
            return seq

    def advance(self, key: tuple) -> int:
        return self._get(key).advance()

    def peek(self, key: tuple) -> int:
        return self._get(key).peek()

    def reset(self) -> None:
        with self._lock:
            self._seqs.clear()

_PICK_ROTATION_POOL = _RotationPool()

def _rotation_bucket(repo_key: str, agent_type: str, scene_id: str,
                     runtime_ids) -> tuple:
    return (repo_key or "", agent_type or "", scene_id or "",
            tuple(sorted(int(rid) for rid in runtime_ids if rid)))

def _next_rotation_seq(key: tuple) -> int:
    return _PICK_ROTATION_POOL.advance(key)

def _peek_rotation_seq(key: tuple) -> int:
    return _PICK_ROTATION_POOL.peek(key)

def _engine_loads(engine_ids: list[int]) -> dict[int, int]:
    if not engine_ids:
        return {}
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            placeholders = ",".join("?" * len(engine_ids))
            c.execute(
                "SELECT ar.id, COALESCE(ar.busy_slots, 0), "
                "(SELECT COUNT(*) FROM agent_tasks t WHERE t.runtime_id=ar.id "
                " AND t.status IN ('running','dispatched','pending_self_report')) "
                "FROM agent_runtimes ar "
                f"WHERE ar.id IN ({placeholders})",
                tuple(engine_ids))
            return {int(r[0]): max(int(r[1] or 0), int(r[2] or 0))
                    for r in c.fetchall()}
        except Exception as e:
            log.debug(f"_engine_loads busy query degraded: {e}")
        try:
            c = db.cursor()
            placeholders = ",".join("?" * len(engine_ids))
            c.execute(
                "SELECT runtime_id, COUNT(*) FROM agent_tasks "
                f"WHERE runtime_id IN ({placeholders}) "
                "AND status IN ('running','dispatched','pending_self_report') "
                "GROUP BY runtime_id",
                tuple(engine_ids))
            return {r[0]: int(r[1] or 0) for r in c.fetchall()}
        except Exception as e:
            log.warning(f"_engine_loads failed: {e}")
            _decision_log("engine_loads", result="fail_open", detail=str(e),
                          engine_count=len(engine_ids))
            return {}

def _attach_loads(members: list[dict]) -> list[dict]:
    if not members:
        return members
    loads = _engine_loads([m.get("runtime_id") for m in members if m.get("runtime_id")])
    return [dict(m, load=loads.get(m.get("runtime_id"), 0)) for m in members]

def _engine_tags_by_ids(engine_ids: list[int]) -> dict[int, list[str]] | None:
    ids = [rid for rid in engine_ids if rid]
    if not ids:
        return {}
    db, lock = _db()
    with lock:
        try:
            c = db.cursor()
            placeholders = ",".join("?" * len(ids))
            c.execute(
                "SELECT runtime_id, tag FROM engine_capabilities "
                f"WHERE enabled=1 AND runtime_id IN ({placeholders})",
                tuple(ids))
            out: dict[int, list[str]] = {}
            for rid, tag in c.fetchall():
                out.setdefault(rid, []).append(tag)
            return out
        except Exception as e:
            log.warning(f"_engine_tags_by_ids failed: {e}")
            return None

def _decision_candidates(cand: list[dict], cfg: dict, agent_type: str) -> list[dict]:
    if not cand:
        return []
    if not log.isEnabledFor(logging.INFO):
        return []
    rids = [m.get("runtime_id") for m in cand if m.get("runtime_id")]
    tags_map = _engine_tags_by_ids(rids) if agent_type else None
    out = []
    for m in cand:
        rid = m.get("runtime_id")
        if tags_map is None:
            _tags = None
        else:
            _tags = tags_map.get(rid, [])
        out.append({"rid": rid, "priority": m.get("priority"),
                    "load": m.get("load", 0),
                    "reasons": _candidate_reject_reasons(
                        m, cfg, agent_type, tags=_tags)})
    return out

def _pick_decision(cand: list[dict], *, repo_key: str = "", agent_type: str = "",
                   scene_id: str = "", scope: str = "", rule: str = "order",
                   cfg: dict | None = None, advance: bool = True,
                   members: list[dict] | None = None) -> dict | None:
    if not cand:
        return None
    if cfg is None:
        cfg = load_engine_selection()
    log_members = members if members is not None else cand
    _rule = (rule or "").strip().lower()
    if _rule not in ("order", "random"):
        log.warning(f"_pick_decision: unknown rule '{rule}' in engine-selection config, "
                    f"falling back to legacy random semantics")
        _rule = "random"
    if _rule == "random":
        picked = random.choice(cand)
        _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, scope=scope, rule=_rule, result="selected",
                      selected=picked["runtime_id"], reason=f"scope={scope} rule=random",
                      candidates=_decision_candidates(log_members, cfg, agent_type))
        return picked
    prio_min = min(m.get("priority", 0) for m in cand)
    tier = [m for m in cand if m.get("priority", 0) == prio_min]
    load_min = min(m.get("load", 0) for m in tier)
    least = sorted([m for m in tier if m.get("load", 0) == load_min],
                   key=lambda m: m["runtime_id"])
    if len(least) == 1:
        picked = least[0]
        rotation_seq = None
        reason = (f"scope={scope} rule={_rule} priority={prio_min} "
                  f"load={load_min} rotation=1")
    else:
        bucket = _rotation_bucket(repo_key, agent_type, scene_id,
                                  [m["runtime_id"] for m in tier])
        seq = _next_rotation_seq(bucket) if advance else _peek_rotation_seq(bucket)
        picked = least[seq % len(least)]
        rotation_seq = seq
        reason = (f"scope={scope} rule={_rule} priority={prio_min} "
                  f"load={load_min} rotation={seq % len(least)}/{len(least)}")
    _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                  scene_id=scene_id, scope=scope, rule=_rule, result="selected",
                  selected=picked["runtime_id"], reason=reason,
                  rotation_seq=rotation_seq,
                  candidates=_decision_candidates(log_members, cfg, agent_type))
    return picked

def _best_health_fallback(members: list[dict]) -> int | None:
    try:
        from src.domains.runtime.engine.health_scorer import best_fallback
        rids = [m["runtime_id"] for m in members if m.get("runtime_id")]
        return best_fallback(rids)
    except Exception as e:
        log.warning(f"_best_health_fallback failed: {e}")
        return members[0]["runtime_id"] if members else None

POOL_SOURCE_SCENE = "scene"
POOL_SOURCE_AUTO = "auto"
POOL_SOURCE_DIRECTED = "directed"
POOL_SOURCE_SCENE_MISSING = "scene_missing"

POOL_EXPLICIT_SOURCES = (POOL_SOURCE_SCENE, POOL_SOURCE_DIRECTED)


def single_engine_pool_fields(engine_id) -> dict:
    try:
        rid = int(engine_id or 0)
    except (TypeError, ValueError):
        rid = 0
    return {
        "pool_engine_ids": json.dumps([rid]),
        "pool_engine_source": POOL_SOURCE_AUTO,
        "pool_explicit": 1,
    }


def resolve_pool_explicit(pool_engine_ids, pool_engine_source: str = "",
                          scene_id: str = "", hint: int | None = None,
                          pool_engine_uids: str = "") -> int:
    if hint is not None:
        return 1 if int(hint) else 0
    _ids = (pool_engine_ids or "").strip() if isinstance(pool_engine_ids, str) else (
        "1" if pool_engine_ids else "")
    _uids = (pool_engine_uids or "").strip() if isinstance(pool_engine_uids, str) else (
        "1" if pool_engine_uids else "")
    if (not _ids or _ids == "[]") and (not _uids or _uids == "[]"):
        return 0
    _src = (pool_engine_source or "").strip()
    if _src in POOL_EXPLICIT_SOURCES:
        return 1
    if _src:
        return 0
    if scene_id:
        return 1
    return 0

_SCENE_MISSING_ALERT_WINDOW_DEFAULT = 300
_SCENE_MISSING_ALERT_WINDOW_MAX = 86400


def _scene_missing_alert_window_seconds(raw: str | None = None) -> int:
    if raw is None:
        raw = os.environ.get("SCENE_MISSING_ALERT_WINDOW", "")
    _txt = str(raw).strip()
    if not _txt:
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    try:
        _val = int(_txt)
    except (TypeError, ValueError):
        log.warning(f"SCENE_MISSING_ALERT_WINDOW={_txt!r} 非法（须为秒数整数），"
                    f"回落默认 {_SCENE_MISSING_ALERT_WINDOW_DEFAULT}s")
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    if _val <= 0 or _val > _SCENE_MISSING_ALERT_WINDOW_MAX:
        log.warning(f"SCENE_MISSING_ALERT_WINDOW={_val} 越界"
                    f"（允许 1..{_SCENE_MISSING_ALERT_WINDOW_MAX}），"
                    f"回落默认 {_SCENE_MISSING_ALERT_WINDOW_DEFAULT}s")
        return _SCENE_MISSING_ALERT_WINDOW_DEFAULT
    return _val


_SCENE_MISSING_ALERT_WINDOW_SECONDS = _scene_missing_alert_window_seconds()
_SCENE_MISSING_ALERT_MAX_KEYS = 512
_SCENE_MISSING_ALERT_TTL_SECONDS = 3600
_scene_missing_alert_state: dict = {}
_scene_missing_alert_lock = threading.Lock()


def resolve_scene_user_scope(repo_key: str, issue_id, actor: str = "") -> tuple[str, int]:
    _scene_id, _scene_uid = "", 0
    try:
        from src.api.session_store import get_issue_scene
        _scene_id, _scene_uid = get_issue_scene(repo_key, issue_id) or ("", 0)
    except Exception as _se:
        log.warning(f"Pipeline emit: get_issue_scene failed for repo={repo_key} "
                    f"issue={issue_id}: {_se}")
    _scene_uid = _scene_uid or 0
    if not _scene_uid:
        try:
            _scene_uid = _repo_user_id(repo_key, issue_creator=actor) or 0
        except Exception:
            _scene_uid = 0
    return (_scene_id or "default"), _scene_uid


def log_directed_fallback(directive, runtime_id, pool_engine_ids, repo_key: str,
                          agent_type: str = "", seq=0) -> str:
    _final_desc = "broadcast"
    try:
        if runtime_id:
            _final_desc = f"{engine_name(runtime_id) or '-'}(id={runtime_id})"
        elif pool_engine_ids:
            try:
                _warn_ids = [int(x) for x in (json.loads(pool_engine_ids) or [])]
            except Exception:
                _warn_ids = []
            if len(_warn_ids) == 1:
                _final_desc = f"{engine_name(_warn_ids[0]) or '-'}(id={_warn_ids[0]})"
            elif _warn_ids:
                _final_desc = "pool:" + ",".join(str(x) for x in _warn_ids)
    except Exception as _e:
        log.warning(f"dispatch_directed: describe selected engine failed: {_e}")
    _pool_desc = pool_engine_ids or "\"\""
    _body = (f"dispatch_directed: engine_config.runtime_id={directive.get('requested')} "
             f"not used, fallback to global pool; reason={directive.get('reason') or 'unavailable'}; "
             f"selected_engine={_final_desc}; pool_engine_ids={_pool_desc}; "
             f"repo={repo_key} agent={agent_type} seq={seq}")
    log.warning(_body)
    return _body


def directed_pool_engine_ids(runtime_id: int) -> str:
    return json.dumps([int(runtime_id)])


def parse_engine_config_runtime_id(engine_config) -> int:
    if engine_config is None or isinstance(engine_config, bool):
        return 0
    _raw = engine_config
    if isinstance(engine_config, dict):
        _type = str(engine_config.get("type") or "runtime").strip().lower()
        if _type not in ("runtime", ""):
            return 0
        _raw = engine_config.get("runtime_id", 0)
    if isinstance(_raw, (int, float)):
        _rid = int(_raw)
    elif isinstance(_raw, str):
        _s = _raw.strip()
        if not _s.isdigit():
            return 0
        _rid = int(_s)
    else:
        return 0
    return _rid if _rid > 0 else 0


def resolve_directive_engine(engine_config, repo_key: str, agent_type: str = "",
                             user_id: int = 0, scene_id: str = "") -> dict:
    _out = {"requested": 0, "runtime_id": 0, "hit": False, "reason": "",
            "engine_name": "", "tag_mismatch": False}
    requested = parse_engine_config_runtime_id(engine_config)
    if not requested:
        return _out
    _out["requested"] = requested
    try:
        cfg = load_engine_selection()
        members = _engines_by_ids([requested], _norm_repo(repo_key), cfg)
    except Exception as e:
        _out["reason"] = f"lookup_failed: {e}"[:200]
        log.warning(f"resolve_directive_engine: lookup runtime_id={requested} failed: {e}")
        return _out
    if not members:
        _out["reason"] = "engine_not_registered"
        return _out
    m = members[0]
    _out["engine_name"] = m.get("name") or ""
    if not _health_ok(m):
        if not m.get("installed"):
            _out["reason"] = "engine_not_installed"
        elif (m.get("status") or "") not in ("online", "active"):
            _out["reason"] = f"engine_not_online(status={m.get('status') or 'offline'})"
        elif not m.get("healthy"):
            _out["reason"] = "engine_unhealthy"
        else:
            _out["reason"] = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
        return _out
    if repo_key and repo_is_private(repo_key):
        if not user_id:
            user_id = _repo_user_id(repo_key)
        _priv_reason = _member_private_repo_auth_reason(
            m, repo_key, user_id=user_id, enforce_loop=True,
            scene_id=scene_id, agent_type=agent_type)
        if _priv_reason:
            _out["reason"] = _priv_reason
            log.warning(f"dispatch_directed: private repo {repo_key} rejects "
                        f"public/unauthorized/unbound target runtime_id={requested} "
                        f"scene={scene_id or '-'} reason_code={_priv_reason}")
            return _out
    _out.update({"runtime_id": requested, "hit": True, "reason": "hit"})
    if agent_type:
        try:
            _tag_hit = bool(_filter_by_tags([m], agent_type))
        except Exception as _tag_e:
            log.warning(f"resolve_directive_engine: capability tag lookup failed for "
                        f"runtime_id={requested}: {_tag_e}")
            _tag_hit = True
        if not _tag_hit:
            _out["tag_mismatch"] = True
            log.warning(
                f"dispatch_directed: engine_config.runtime_id={requested} "
                f"({m.get('name') or '-'}) has no capability tag for agent={agent_type}; "
                f"explicit directive takes precedence over the pool tag filter "
                f"(pool selection would exclude it)")
    return _out


def _select_rid_from_members(members: list[dict], cfg: dict, repo_key: str,
                             agent_type: str, scene_id: str,
                             *, advance: bool = True,
                             log_members: list[dict] | None = None,
                             repo_sets: dict | None = None
                             ) -> tuple[int | None, str]:
    repo = _norm_repo(repo_key)
    if log_members is None:
        log_members = members
    if repo_sets is None:
        repo_sets = {}

    def _log_zero_dispatch(result: str, reason: str, selected=None) -> None:
        _decision_log("pick_engine", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, result=result, selected=selected,
                      reason=reason,
                      candidates=_decision_candidates(log_members, cfg, agent_type))

    tmp_ratios: dict = {}
    if _tmp_headroom_guard_on() and members:
        tmp_ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in members]) or {}

    for scope in cfg.get("scopes") or ["repo", "global", "local"]:
        cand = _apply_filters([m for m in members if _member_scope(m, repo, repo_sets) == scope], cfg)
        if not cand:
            continue
        cand = _filter_by_health(cand)
        if not cand:
            continue
        cand = _filter_by_tmp_headroom(cand, tmp_ratios)
        if not cand:
            continue
        picked = _pick_decision(cand, repo_key=repo_key, agent_type=agent_type,
                                scene_id=scene_id, scope=scope,
                                rule=cfg.get("rule") or "order", cfg=cfg,
                                advance=advance, members=log_members)
        if picked is not None:
            return picked["runtime_id"], scope
    all_cand = _filter_by_tmp_headroom(_apply_filters(members, cfg), tmp_ratios)
    if all_cand:
        _best = _best_health_fallback(all_cand)
        if _best:
            log.info(f"pick_engine: all scopes unhealthy, fallback to best={_best}")
            _log_zero_dispatch("selected", "health_fallback", selected=_best)
            return _best, "fallback"
    _log_zero_dispatch("engine_unavailable", "all_scopes_unhealthy")
    return None, ""

def pick_engine(repo_key: str, agent_type: str, fallback_runtime_id: int = 0,
                scene_id: str = "", user_id: int = 0,
                issue_creator: str = "", decision_out: dict | None = None) -> int | None:
    cfg = load_engine_selection()

    def _log_pick_decision(result: str, selected=None, reason: str = "",
                           members=None) -> None:
        _decision_log(
            "pick_engine", repo_key=repo_key, agent_type=agent_type, scene_id=scene_id,
            result=result, selected=selected, reason=reason,
            candidates=_decision_candidates(list(members or []), cfg, agent_type),
        )

    if not cfg.get("enabled", True):
        _log_pick_decision("disabled")
        return None
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    _plugin_mode = False
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        _plugin_mode = bool(is_plugin_mode())
    except Exception:
        _plugin_mode = False
    if _plugin_mode and not _private_repo:
        _log_pick_decision("plugin_broadcast")
        return 0
    _binding_status = ""
    if scene_id:
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_binding
            _binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo, user_id=user_id)
            engine_ids = (_binding or {}).get("engine_ids") or []
            engine_uids = (_binding or {}).get("engine_uids") or []
            _binding_status = str((_binding or {}).get("status") or "")
        except Exception:
            engine_ids, engine_uids = [], []
            _binding_status = ""
    else:
        engine_ids, engine_uids = [], []
    _binding_declared = bool(engine_uids or engine_ids)
    if _private_repo and not _binding_declared and scene_id:
        _scene_selector = None
        try:
            _scene_selector = get_scene_engine_selector(
                scene_id, agent_type, repo_key=repo, user_id=user_id)
        except Exception as _sel_e:
            log.warning(f"pick_engine: private repo {repo_key} scene selector lookup failed: {_sel_e}")
        if _scene_selector and (_scene_selector.get("tags") or []):
            _matched, _sel_dropped = selector_candidate_engines(
                _scene_selector, agent_type, repo_key=repo_key, user_id=user_id,
                scene_id=scene_id, enforce_loop=True)
            if not _matched:
                _sel_reason = private_repo_dropped_reason(_sel_dropped)
                log.warning(f"pick_engine: private repo {repo_key} scene={scene_id} "
                            f"agent={agent_type} selector has no authorized dedicated workagent "
                            f"reason_code={_sel_reason} dropped={_sel_dropped}")
                _log_pick_decision("engine_unavailable", reason=_sel_reason, members=[])
                return None
            _rid, _scope = _select_rid_from_members(
                _matched, cfg, repo_key, agent_type, scene_id,
                log_members=_matched, repo_sets={})
            if _rid is not None:
                if _plugin_mode:
                    _log_pick_decision("plugin_broadcast")
                    return 0
                return _rid
            _log_pick_decision("engine_unavailable",
                               reason=REASON_PRIVATE_REPO_UNAVAILABLE,
                               members=_matched)
            return None
    if _private_repo and not _binding_declared:
        log.warning(f"pick_engine: private repo {repo_key} scene={scene_id or '-'} "
                    f"agent={agent_type} has no explicit dedicated workagent binding "
                    f"(status={_binding_status or 'none'}), refuse fallback "
                    f"reason_code={REASON_PRIVATE_REPO_UNBOUND}")
        _log_pick_decision("engine_unavailable", reason=REASON_PRIVATE_REPO_UNBOUND,
                           members=[])
        return None
    all_members: list[dict] = []
    repo_sets: dict = {}
    if engine_uids:
        all_members = _attach_loads(dedupe_engines(_engines_by_uids(engine_uids, repo, cfg)))
    elif engine_ids:
        all_members = _attach_loads(dedupe_engines(_engines_by_ids(engine_ids, repo, cfg, repo_sets)))
    if all_members:
        all_members = _filter_by_device_capacity(all_members, decision_out)
        if not all_members and decision_out is not None:
            decision_out["capacity_blocked"] = True
    if _private_repo and _binding_declared:
        all_members, _priv_reason, _priv_dropped = private_repo_guard(
            all_members, repo_key, user_id=user_id)
        if not all_members:
            _bind_reason = _priv_reason or REASON_PRIVATE_REPO_UNBOUND
            log.warning(f"pick_engine: private repo {repo_key} scene={scene_id or '-'} "
                        f"agent={agent_type} binding has no authorized dedicated workagent "
                        f"reason_code={_bind_reason} dropped={_priv_dropped}")
            _log_pick_decision("engine_unavailable",
                               reason=_bind_reason,
                               members=all_members)
            return None
    if engine_uids or engine_ids:
        members = _filter_by_tags(all_members, agent_type)
        if members:
            rid, _scope = _select_rid_from_members(members, cfg, repo_key,
                                                   agent_type, scene_id,
                                                   log_members=all_members,
                                                   repo_sets=repo_sets)
            if rid is not None:
                if _plugin_mode:
                    _log_pick_decision("plugin_broadcast")
                    return 0
                return rid
            return None
        if _private_repo:
            log.warning(f"pick_engine: private repo {repo_key} scene={scene_id or '-'} "
                        f"agent={agent_type} bound workagent role unavailable, refuse fallback "
                        f"reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}")
            _log_pick_decision("engine_unavailable",
                               reason=REASON_PRIVATE_REPO_UNAVAILABLE,
                               members=all_members)
            return None
    if fallback_runtime_id:
        if not local_engine_recognition_enabled(cfg) and not _engines_by_ids(
                [int(fallback_runtime_id)], repo, cfg):
            _log_pick_decision("fallback", selected=None,
                               reason="fallback_runtime_id_local_engine_hidden",
                               members=all_members)
            return None
        try:
            _fallback_members = _engines_by_ids([int(fallback_runtime_id)], repo, cfg)
            if _fallback_members and not _filter_by_device_capacity(
                    _fallback_members, decision_out):
                if decision_out is not None:
                    decision_out["capacity_blocked"] = True
                _log_pick_decision("fallback", selected=None,
                                   reason="device_capacity_blocked",
                                   members=_fallback_members)
                return None
        except Exception as _fc_e:
            log.debug(f"pick_engine fallback capacity check skipped: {_fc_e}")
        _log_pick_decision("fallback", selected=int(fallback_runtime_id),
                           reason="fallback_runtime_id", members=all_members)
        return int(fallback_runtime_id)
    return None


def _prune_scene_missing_alert_state(now: float) -> None:
    stale = [k for k, v in _scene_missing_alert_state.items()
             if now - float(v.get("last_emit") or 0) > _SCENE_MISSING_ALERT_TTL_SECONDS]
    for k in stale:
        _scene_missing_alert_state.pop(k, None)
    if len(_scene_missing_alert_state) <= _SCENE_MISSING_ALERT_MAX_KEYS:
        return
    overflow = sorted(_scene_missing_alert_state.items(),
                      key=lambda kv: float(kv[1].get("last_emit") or 0))
    for k, _v in overflow[:len(overflow) // 2]:
        _scene_missing_alert_state.pop(k, None)


def _alert_scene_missing(repo_key: str, scene_id: str, agent_type: str = "") -> dict:
    now = _time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _scene_missing_alert_lock:
        _prune_scene_missing_alert_state(now)
        st = _scene_missing_alert_state.get(key)
        if st is None:
            st = {"window_start": now, "last_emit": 0.0, "count": 0,
                  "suppressed": 0, "last_emit_count": 0}
            _scene_missing_alert_state[key] = st
        st["count"] = int(st.get("count") or 0) + 1
        _total = int(st["count"])
        _emitted = now - float(st.get("last_emit") or 0) >= _SCENE_MISSING_ALERT_WINDOW_SECONDS
        if _emitted:
            _suppressed = int(st.get("suppressed") or 0)
            _window_count = _total - int(st.get("last_emit_count") or 0)
            st["last_emit"] = now
            st["last_emit_count"] = _total
            st["suppressed"] = 0
        else:
            st["suppressed"] = int(st.get("suppressed") or 0) + 1
            _suppressed = st["suppressed"]
            _window_count = _total - int(st.get("last_emit_count") or 0)
    if _emitted:
        log.warning(
            f"get_scene_pool_engine_ids: scene_missing (Issue #3790): scene={scene_id} "
            f"repo={repo_key} agent={agent_type} "
            f"pool_engine_source={POOL_SOURCE_SCENE_MISSING} "
            f"window_count={_window_count} suppressed={_suppressed} "
            f"total_count={_total} "
            f"window_seconds={_SCENE_MISSING_ALERT_WINDOW_SECONDS}, "
            f"skip global template fallback for dispatch (Issue #541)")
        _decision_log("pool_engine_source", repo_key=repo_key, agent_type=agent_type,
                      scene_id=scene_id, pool_engine_source=POOL_SOURCE_SCENE_MISSING,
                      window_count=_window_count, suppressed=_suppressed, total_count=_total,
                      result="scene_missing")
    return {"emitted": _emitted, "window_count": _window_count, "suppressed": _suppressed,
            "total_count": _total, "window_seconds": _SCENE_MISSING_ALERT_WINDOW_SECONDS}


def _record_scene_broadcast_disabled(scene_id: str, agent_type: str,
                                      off: list[dict], source_out: dict | None) -> None:
    if not off:
        return
    if source_out is not None:
        source_out["broadcast_disabled_members"] = [
            {"runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
             "reason": "broadcast_disabled"} for m in off]
    log.warning(
        f"get_scene_pool_engine_ids: scene={scene_id} agent={agent_type} "
        f"broadcast_disabled_members="
        f"{[m.get('runtime_id') for m in off]}")


def get_scene_pool_engine_ids(scene_id: str, agent_type: str, repo_key: str = "", user_id: int = 0,
                              issue_creator: str = "", source_out: dict | None = None) -> str | None:
    import json
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    if source_out is not None:
        source_out["broadcast_disabled_members"] = []
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    if _private_repo and not scene_id:
        log.warning(f"get_scene_pool_engine_ids: private repo {repo_key} agent={agent_type} "
                    f"has no Loop binding, refuse public worker fallback "
                    f"reason_code={REASON_PRIVATE_REPO_UNBOUND}")
        if source_out is not None:
            source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNBOUND
        return None
    if scene_id:
        if repo_key:
            try:
                from src.domains.mgmt.pipeline_config import scene_exists_in_repo
                if not scene_exists_in_repo(scene_id, repo_key, user_id=user_id):
                    if source_out is not None:
                        source_out["pool_engine_source"] = POOL_SOURCE_SCENE_MISSING
                    _alert_scene_missing(repo_key, scene_id, agent_type)
            except Exception as _e541:
                log.warning(f"get_scene_pool_engine_ids: repo existence check failed: {_e541}")
        _strict_653 = bool(load_engine_selection().get("strict_scene_engines", True))
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_binding
            _binding_653 = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
            ids = (_binding_653 or {}).get("engine_ids") or []
            _bound_uids = (_binding_653 or {}).get("engine_uids") or []
            _query_err = str((_binding_653 or {}).get("error") or "") \
                if (_binding_653 or {}).get("query_failed") else ""
        except Exception as e:
            log.warning(f"get_scene_pool_engine_ids: scene query failed: {e}")
            if _private_repo and source_out is not None:
                source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
            if _strict_653 or _private_repo:
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=[], healthy_ids=[],
                              result="query_failed_strict")
                return None
            return ""
        if (_binding_653 or {}).get("query_failed"):
            log.warning(f"get_scene_pool_engine_ids: scene query failed: {_query_err}")
            if _private_repo and source_out is not None:
                source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
            if _strict_653 or _private_repo:
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=[], healthy_ids=[],
                              result="query_failed_strict")
                return None
            return ""
        _binding_status_priv = str((_binding_653 or {}).get("status") or "")
        if _private_repo and _binding_status_priv in ("no_scene", "no_node", "unbound", ""):
            log.warning(f"get_scene_pool_engine_ids: private repo {repo_key} scene={scene_id} "
                        f"agent={agent_type} Loop binding status={_binding_status_priv or 'missing'}, "
                        f"refuse public worker fallback reason_code={REASON_PRIVATE_REPO_UNBOUND}")
            if source_out is not None:
                source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNBOUND
            _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_ids=[], healthy_ids=[],
                          result="private_repo_unbound")
            return None
        if _bound_uids:
            members = dedupe_engines(_engines_by_uids(_bound_uids, _norm_repo(repo_key),
                                                      load_engine_selection()))
            _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_uids=_bound_uids,
                          healthy_ids=[m["runtime_id"] for m in members if _health_ok(m)],
                          result="uid_pool_resolved")
            if not members:
                if not _strict_653 and not _private_repo:
                    log.warning(f"get_scene_pool_engine_ids: scene={scene_id} agent={agent_type} "
                                f"bound uids {_bound_uids} missing in agent_runtimes, fallback to "
                                f"broadcast (strict_scene_engines=off, Issue #653)")
                    return ""
                _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_uids=_bound_uids, healthy_ids=[],
                              result="bound_engines_missing")
                if _private_repo and source_out is not None:
                    source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
                return None
            if members:
                _pre_role = list(members)
                members = _filter_by_role(members, agent_type)
                if not members:
                    _log_role_no_candidates("pool_engine_uids", repo_key, agent_type, scene_id, _pre_role)
                    if _private_repo and source_out is not None:
                        source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
                    return None
            if _private_repo:
                members, _priv_reason, _priv_dropped = private_repo_guard(
                    members, repo_key, user_id=user_id)
                if not members:
                    _pool_priv_reason = _priv_reason or REASON_PRIVATE_REPO_UNBOUND
                    log.warning(f"get_scene_pool_engine_ids: private repo {repo_key} scene={scene_id} "
                                f"agent={agent_type} has no authorized dedicated workagent "
                                f"reason_code={_pool_priv_reason} dropped={_priv_dropped}")
                    if source_out is not None:
                        source_out["private_repo_reason"] = _pool_priv_reason
                    return None
            _claimable = _backend_claimable(members)
            if _claimable is not None:
                members = [m for m in members if not _backend_blocked(m, _claimable)]
            _healthy = [m for m in members if _health_ok(m)]
            _on, _off = _split_broadcast_members(_healthy)
            _record_scene_broadcast_disabled(scene_id, agent_type, _off, source_out)
            healthy_ids = [m["runtime_id"] for m in _on]
            if healthy_ids:
                return json.dumps(healthy_ids)
            if _off:
                _directed = _directed_broadcast_off_id(_off)
                _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_uids=_bound_uids,
                              healthy_ids=[_directed],
                              result="directed_single_broadcast_off")
                return json.dumps([_directed])
            _decision_log("pool_engine_uids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_uids=_bound_uids, healthy_ids=[],
                          result="all_offline")
            if _private_repo and source_out is not None:
                source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
            return None
        if ids:
            members = dedupe_engines(_engines_by_ids(ids, _norm_repo(repo_key), load_engine_selection()))
            if not members:
                if not _strict_653:
                    log.warning(f"get_scene_pool_engine_ids: scene={scene_id} agent={agent_type} "
                                f"bound engines {ids} missing in agent_runtimes, fallback to broadcast "
                                f"(strict_scene_engines=off, Issue #653)")
                    return ""
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=ids, healthy_ids=[],
                              result="bound_engines_missing")
                if _private_repo and source_out is not None:
                    source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
                return None
            _pre_role = list(members)
            members = _filter_by_role(members, agent_type)
            if not members:
                _log_role_no_candidates("pool_engine_ids", repo_key, agent_type, scene_id, _pre_role)
                if _private_repo and source_out is not None:
                    source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
                return None
            if _private_repo:
                members, _priv_reason, _priv_dropped = private_repo_guard(
                    members, repo_key, user_id=user_id)
                if not members:
                    _pool_priv_reason = _priv_reason or REASON_PRIVATE_REPO_UNBOUND
                    log.warning(f"get_scene_pool_engine_ids: private repo {repo_key} scene={scene_id} "
                                f"agent={agent_type} has no authorized dedicated workagent "
                                f"reason_code={_pool_priv_reason} dropped={_priv_dropped}")
                    if source_out is not None:
                        source_out["private_repo_reason"] = _pool_priv_reason
                    return None
            _claimable = _backend_claimable(members)
            _dropped = []
            for m in members:
                if _backend_blocked(m, _claimable):
                    _dropped.append({"rid": m.get("runtime_id"), "name": m.get("name") or "",
                                     "reason": "backend_unavailable"})
                    continue
                if not _health_ok(m):
                    if (m.get("status") or "") != "online":
                        _why = f"status={m.get('status') or 'offline'}"
                    else:
                        _why = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
                    _dropped.append({"rid": m.get("runtime_id"), "name": m.get("name") or "", "reason": _why})
            _healthy = [
                m for m in members
                if not _backend_blocked(m, _claimable) and _health_ok(m)
            ]
            _on, _off = _split_broadcast_members(_healthy)
            for m in _off:
                _dropped.append({"rid": m.get("runtime_id"), "name": m.get("name") or "",
                                 "reason": "broadcast_disabled"})
            _record_scene_broadcast_disabled(scene_id, agent_type, _off, source_out)
            healthy_ids = [m["runtime_id"] for m in _on]
            if healthy_ids:
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=ids,
                              healthy_ids=healthy_ids, dropped=_dropped,
                              result="healthy_pool")
                return json.dumps(healthy_ids)
            if _off:
                _directed = _directed_broadcast_off_id(_off)
                _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                              scene_id=scene_id, bound_engine_ids=ids,
                              healthy_ids=[_directed],
                              result="directed_single_broadcast_off")
                return json.dumps([_directed])
            _decision_log("pool_engine_ids", repo_key=repo_key, agent_type=agent_type,
                          scene_id=scene_id, bound_engine_ids=ids,
                          healthy_ids=[], dropped=_dropped,
                          result="all_offline")
            if _private_repo and source_out is not None:
                source_out["private_repo_reason"] = REASON_PRIVATE_REPO_UNAVAILABLE
            return None
    return ""

def _pick_local_engine(user_id: int = 0, agent_type: str = "") -> int | None:
    if disable_recognize_local_engine():
        return None
    cand = query_engines("", "local")
    cand = _apply_filters([dict(m, scope="local") for m in cand], load_engine_selection())
    if agent_type:
        cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, agent_type)]
    if user_id:
        try:
            _hn = engine_host()
            _own = [m for m in cand if (m.get("host_name") or "") == _hn]
            if _own:
                cand = _own
        except Exception as e:
            log.debug(f"engine-select: local host filter skipped (user_id={user_id}): {e}")
    if not cand:
        return None
    if user_id:
        _seed_src = str(user_id)
        try:
            _seed = int(_seed_src)
        except ValueError:
            import hashlib as _hl
            _seed = int(_hl.md5(_seed_src.encode("utf-8")).hexdigest()[:12], 16)
        _ids = sorted(r["runtime_id"] for r in cand)
        return _ids[_seed % len(_ids)]
    return min(cand, key=lambda r: r["runtime_id"])["runtime_id"]


def resolve_chat_engine(user_id: int = 0, username: str = "", repo_key: str = "",
                        agent_type: str = "chat") -> int | None:
    at = (agent_type or "chat").strip().lower()
    try:
        rid = _pick_local_engine(user_id, agent_type=at)
    except Exception:
        rid = None
    if rid:
        return rid
    plans = (
        ("user", "", {"username": username, "user_id": user_id}),
        ("repo", repo_key, {"username": username, "user_id": user_id}),
        ("global", "", {}),
    )
    for scope, rk, extra in plans:
        try:
            cand = query_engines(rk, scope, agent_type=at, **extra)
            cand = _apply_filters([dict(m, scope=scope) for m in cand], load_engine_selection())
            cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, at)]
        except Exception:
            continue
        if cand:
            return min(cand, key=lambda r: r["runtime_id"])["runtime_id"]
    return None


def get_scene_engine_priorities(scene_id: str, agent_type: str, repo_key: str = "",
                                user_id: int = 0) -> str:
    if not scene_id:
        return ""
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
        if not isinstance(binding, dict) or binding.get("status") != "bound":
            return ""
        priorities = binding.get("engine_priorities") or {}
        if not priorities:
            return ""
        return json.dumps(priorities, ensure_ascii=False, sort_keys=True)
    except Exception as e:
        log.warning(f"get_scene_engine_priorities: scene query failed: {e}")
        return ""


def resolve_local_engine(user_id: int = 0, agent_type: str = "") -> int | None:
    _hide_local = disable_recognize_local_engine()
    now = _time.time()
    _ck = _resolve_local_cache.get("expires", 0)
    if not _hide_local and _ck > now and not user_id and not agent_type:
        return _resolve_local_cache.get("result")
    _local_rid = _pick_local_engine(user_id, agent_type=agent_type)
    if _local_rid:
        return int(_local_rid)
    cand = query_engines("", "global")
    cand = _apply_filters([dict(m, scope="global") for m in cand], load_engine_selection())
    if agent_type:
        _role_trace = list(cand)
        cand = [m for m in cand if engine_allows_role(m.get("runtime_id") or 0, agent_type)]
    if not cand:
        if agent_type and _role_trace:
            _log_role_no_candidates("resolve_local_engine", "", agent_type, "", _role_trace)
        return None
    if user_id:
        _seed_src = str(user_id)
        try:
            _seed = int(_seed_src)
        except ValueError:
            import hashlib as _hl
            _seed = int(_hl.md5(_seed_src.encode("utf-8")).hexdigest()[:12], 16)
        _ids = sorted(r["runtime_id"] for r in cand)
        result = _ids[_seed % len(_ids)]
    else:
        result = min(cand, key=lambda r: (r["runtime_id"]))["runtime_id"]
    if not user_id and not agent_type and not _hide_local:
        _resolve_local_cache["result"] = result
        _resolve_local_cache["expires"] = _time.time() + _RESOLVE_LOCAL_TTL
    return result

def resolve_default_engine(repo_key: str, agent_type: str = "") -> int | None:
    cfg = load_engine_selection()
    if not cfg.get("enabled", True):
        return None
    for scope in cfg.get("scopes") or ["repo", "global", "local"]:
        cand = query_engines(repo_key, scope, agent_type=agent_type)
        cand = [dict(m, scope=scope) for m in cand]
        cand = _apply_filters(cand, cfg)
        if not cand:
            continue
        if cfg.get("rule") == "order":
            return min(cand, key=lambda r: (r["runtime_id"]))["runtime_id"]
        return random.choice(cand)["runtime_id"]
    return None

def _fold_col(col: str) -> str:
    from src.kernel.session_manager import _is_mysql_backend
    return col if _is_mysql_backend() else f"LOWER({col})"

def query_engines(repo_key: str, scope: str, agent_type: str = "", username: str = "",
                  user_id: int | str = 0, _raise_on_failure: bool = False) -> list[dict]:
    repo = _norm_repo(repo_key)
    db, lock = _db()
    user_repos = set()
    if username and scope == "repo" and not repo:
        try:
            from src.kernel.repo_key import from_repo_key
            from src.domains.mgmt.public import get_user_repos as _get_user_repos
            for _ur in (_get_user_repos(str(user_id or "")) or []):
                user_repos.add(from_repo_key(_ur.get("repo_key") or ""))
        except Exception as _e:
            log.warning(f"query_engines: get_user_repos failed: {_e}")
    with lock:
        c = db.cursor()
        try:
            if scope == "repo":
                if repo:
                    _ph, _args = repo_key_in_params(repo)
                    _fargs = [repo_key_claim_fold(a) for a in _args]
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,''),"
                        " COALESCE(rc.repo_key,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='repo' AND rc.status='active' "
                        f"AND ({_fold_col('rc.owner_id')} IN ({_ph}) OR {_fold_col('rc.repo_key')} IN ({_ph})"
                        " OR rc.id IN (SELECT credential_id FROM grape_t_runtime_credential_repos"
                        f" WHERE {_fold_col('repo_key')} IN ({_ph}))) ORDER BY r.id",
                        _fargs * 3)
                else:
                    from src.kernel.repo_key import repo_key_candidates
                    _repo_cands: list[str] = []
                    for _r in sorted(user_repos):
                        for _c in repo_key_candidates(_r):
                            _f = repo_key_claim_fold(_c)
                            if _f and _f not in _repo_cands:
                                _repo_cands.append(_f)
                    if not _repo_cands:
                        c.execute(
                            "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                            " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                            " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                            " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                            " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                            "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                            "WHERE 1=0")
                    else:
                        _ph2 = ",".join("?" * len(_repo_cands))
                        c.execute(
                            "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                            " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                            " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                            " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                            " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,''),"
                            " COALESCE(rc.repo_key,'')"
                            "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                            "WHERE r.credential_id>0 AND rc.scope='repo' AND rc.status='active' "
                            f"AND ({_fold_col('rc.owner_id')} IN ({_ph2}) OR {_fold_col('rc.repo_key')} IN ({_ph2})"
                            " OR rc.id IN (SELECT credential_id FROM grape_t_runtime_credential_repos"
                            f" WHERE {_fold_col('repo_key')} IN ({_ph2}))) ORDER BY r.id",
                            tuple(_repo_cands) * 3)
            elif scope == "local":
                if disable_recognize_local_engine():
                    return []
                c.execute(
                    "SELECT id, name, status, healthy, installed, credential_id, last_seen_at, '', '', '',"
                    " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=agent_runtimes.id AND enabled=1),"
                    " COALESCE(alias,''), COALESCE(scene_tags,''), org_id, COALESCE(host_name,''), "
                    " COALESCE(LOWER(engine_uid),''), COALESCE(role_tags,'')"
                    "FROM agent_runtimes WHERE credential_id=0 ORDER BY id")
            elif scope == "user":
                _uid_s = str(user_id or "").strip()
                if _uid_s:
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' "
                        "AND (rc.owner_id=? OR (COALESCE(rc.owner_id,'')='' AND rc.owner_name=?)) ORDER BY r.id",
                        (_uid_s, username or ""))
                elif username:
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' AND rc.owner_name=? ORDER BY r.id", (username,))
                else:
                    c.execute(
                        "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                        " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                        " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                        " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                        "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                        "WHERE r.credential_id>0 AND rc.scope='user' AND rc.status='active' ORDER BY r.id")
            else:
                c.execute(
                    "SELECT r.id, r.name, r.status, r.healthy, r.installed, r.credential_id, r.last_seen_at, "
                    " COALESCE(rc.device_name,''), COALESCE(rc.owner_name,''), COALESCE(rc.owner_id,''),"
                    " (SELECT GROUP_CONCAT(tag) FROM engine_capabilities WHERE runtime_id=r.id AND enabled=1),"
                    " COALESCE(r.alias,''), COALESCE(r.scene_tags,''), r.org_id, "
                        " '' AS host_name, COALESCE(LOWER(r.engine_uid),''), COALESCE(r.role_tags,'')"
                    "FROM agent_runtimes r LEFT JOIN runtime_credentials rc ON rc.id=r.credential_id "
                    "WHERE r.credential_id>0 AND rc.scope='global' AND rc.status='active' ORDER BY r.id")
            rows = c.fetchall()
        except Exception as e:
            if _raise_on_failure:
                raise
            log.warning(f"query_engines({scope}) failed: {e}")
            return []
    out = []
    _crepo_map: dict = {}
    if scope == "repo" and rows:
        try:
            _cids = [int(r[5] or 0) for r in rows if int(r[5] or 0) > 0]
            from src.domains.runtime.public import credential_repo_map as _crm
            _crepo_map = _crm(_cids) or {}
        except Exception as _cme:
            log.warning(f"query_engines(repo) repo set resolve failed: {_cme}")
            _crepo_map = {}
    for r in rows:
        if scope == "repo":
            _repo_labels = set()
            _repo_owner = _fold_repo(r[9] or "")
            if _repo_owner:
                _repo_labels.add(_repo_owner)
            _repo_primary = _fold_repo(r[17] or "") if len(r) > 17 else ""
            if _repo_primary:
                _repo_labels.add(_repo_primary)
            for _k in (_crepo_map.get(int(r[5] or 0)) or ()):
                _folded_k = _fold_repo(_k or "")
                if _folded_k:
                    _repo_labels.add(_folded_k)
            if repo:
                if _fold_repo(repo_key) not in _repo_labels:
                    continue
            elif username and user_repos and not (
                    _repo_labels & {repo_key_claim_fold(u) for u in user_repos}):
                continue
        if agent_type:
            tags_str = r[10] or ""
            tags = [t.strip() for t in tags_str.split(",") if t.strip()]
            if agent_type not in tags and "all" not in tags:
                continue
        try:
            _scene_tags = json.loads(r[12]) if r[12] else ["default"]
            if not isinstance(_scene_tags, list):
                _scene_tags = ["default"]
        except Exception:
            _scene_tags = ["default"]
        out.append({
            "runtime_id": r[0], "name": r[1], "status": r[2] or "offline", "healthy": bool(r[3]),
            "installed": bool(r[4]), "credential_id": r[5] or 0, "last_seen_at": r[6] or "",
            "device_name": r[7] or "", "owner_name": r[8] or "",
            "owner_id": r[9] or "",
            "scope": scope,
            "tags": [t.strip() for t in (r[10] or "").split(",") if t.strip()],
            "alias": r[11] or "",
            "scene_tags": _scene_tags,
            "org_id": normalize_org_id(r[13]),
            "host_name": (r[14] or "") if len(r) > 14 else "",
            "engine_uid": (r[15] or "") if len(r) > 15 else "",
            "role_tags_raw": (r[16] or "") if len(r) > 16 else "",
        })
    return out

_ENGINE_DETACH_SUGGESTED_SECONDS = 8 * 3600


def engine_detach_after_seconds() -> int:
    from src.kernel.config import env_int
    return env_int("ENGINE_DETACH_AFTER_SECONDS", 0, minimum=0,
                   why="失联引擎软归档阈值（秒）；0 表示禁用，建议 28800（8h）；"
                       "8h 建议值来源 docs/weekly-06/engine-binding-truth-sync-design.md")


def engine_archive_policy() -> dict:
    _after = engine_detach_after_seconds()
    return {
        "enabled": _after > 0,
        "after_seconds": _after,
        "suggested_after_seconds": _ENGINE_DETACH_SUGGESTED_SECONDS,
    }

def cleanup_scene_engine_bindings(rid_list: list, commit: bool = True) -> int:
    if not rid_list:
        return 0
    import json as _json
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    rid_set = set(rid_list)
    changed_rows = []
    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt import public as _mgmt_scene_cl
            rows = _mgmt_scene_cl.list_active_scene_nodes()
        except Exception as _e:
            log.warning(f"cleanup_scene_engine_bindings: query scenes failed: {_e}")
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for row_id, nodes_str in rows:
            try:
                nodes = _json.loads(nodes_str or "[]") if nodes_str else []
            except Exception:
                continue
            changed = False
            for node in nodes:
                eids = node.get("engine_runtime_ids") or []
                if not eids:
                    continue
                new_eids = [eid for eid in eids if eid not in rid_set]
                if len(new_eids) != len(eids):
                    node["engine_runtime_ids"] = new_eids
                    changed = True
            if changed:
                try:
                    from src.domains.runtime.engine.scene_nodes_write import (
                        write_scene_nodes as _wsn_cl, content_hash as _ch_cl)
                    _rc_cl = _wsn_cl(_json.dumps(nodes, ensure_ascii=False), row_id,
                                     _ch_cl(nodes_str or ""), c, now, log)
                    if _rc_cl in ("updated", "local", "skipped"):
                        changed_rows.append(row_id)
                    elif _rc_cl == "mismatch":
                        log.warning(f"cleanup_scene_engine_bindings: scene {row_id} "
                                    f"changed concurrently, transform skipped")
                    else:
                        log.warning(f"cleanup_scene_engine_bindings: scene {row_id} "
                                    f"lib write failed, intent queued for retry")
                except Exception as _e:
                    log.warning(f"cleanup_scene_engine_bindings: update scene {row_id} failed: {_e}")
        if commit:
            db.commit()
    return len(changed_rows)


def log_engine_rows_merged(rid_map: dict, credential_id, reason: str = "") -> None:
    if not rid_map:
        return
    _cid = credential_id
    if isinstance(_cid, str) and _cid.isdigit():
        _cid = int(_cid)
    log.info("engine_change_event: %s", json.dumps({
        "event": "engine_rows_merged",
        "credential_id": _cid,
        "reason": reason,
        "engines_affected": len({int(v) for v in rid_map.values()}),
        "id_mapping": {str(k): int(v) for k, v in rid_map.items()},
    }, ensure_ascii=False))


def merge_duplicate_engine_rows(credential_id: int, c=None) -> dict:
    from src.kernel.session_manager import db, db_lock
    _own_tx = c is None
    if _own_tx:
        with db_lock:
            c = db.cursor()
            return _merge_duplicate_engine_rows_locked(credential_id, c, _own_tx)
    return _merge_duplicate_engine_rows_locked(credential_id, c, _own_tx)


def _engine_uid_by_rid(c, runtime_id) -> str:
    try:
        row = c.execute("SELECT COALESCE(engine_uid,'') FROM agent_runtimes WHERE id=?",
                        (int(runtime_id or 0),)).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def get_detached_engine_hints(scene_row_id: int = 0, runtime_ids: list | None = None,
                              repo_key: str = "") -> dict:
    from src.kernel import db_registry
    out: list = []

    def _degraded(reason: str, exc: Exception) -> dict:
        log.warning(
            f"get_detached_engine_hints: degraded ({reason}) {db_registry.conn_facts('runtime')} "
            f"scene_row_id={scene_row_id} runtime_ids={len(runtime_ids or [])} "
            f"repo_key={repo_key or '-'}: {exc}")
        return {"hints": out, "degraded": True, "reason": reason}

    if not scene_row_id and not runtime_ids:
        return {"hints": out, "degraded": False, "reason": ""}
    _rids: list = list(runtime_ids or [])

    try:
        with db_registry.cursor_for("runtime") as c:
            if scene_row_id:
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    "FROM scene_engine_detach_log WHERE scene_row_id=? AND (rebound_at='' OR rebound_at IS NULL)",
                    (scene_row_id,))
            elif repo_key:
                _ph = ",".join("?" * len(_rids))
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    f"FROM scene_engine_detach_log WHERE runtime_id IN ({_ph}) AND repo_key=? "
                    "AND (rebound_at='' OR rebound_at IS NULL)",
                    (*_rids, repo_key))
            else:
                _ph = ",".join("?" * len(_rids))
                c.execute(
                    "SELECT scene_row_id, scene_id, node_tag, runtime_id, runtime_name, "
                    "detached_at, affected_autopilot_tasks "
                    f"FROM scene_engine_detach_log WHERE runtime_id IN ({_ph}) "
                    "AND (rebound_at='' OR rebound_at IS NULL)",
                    tuple(_rids))
            import json as _json
            for r in c.fetchall():
                try:
                    _aff = _json.loads(r[6]) if r[6] else []
                except Exception:
                    _aff = []
                out.append({
                    "scene_row_id": r[0], "scene_id": r[1] or "", "node_tag": r[2] or "",
                    "runtime_id": r[3], "runtime_name": r[4] or "",
                    "engine_uid": _engine_uid_by_rid(c, r[3]),
                    "detached_at": r[5] or "", "affected_autopilot_tasks": _aff or [],
                })
    except db_registry.DomainUnavailable as e:
        return _degraded("domain", e)
    except Exception as e:
        return _degraded("query", e)
    return {"hints": out, "degraded": False, "reason": ""}


def soft_archive_zombie_runtime(c, runtime_id: int, runtime_name: str = "",
                                now_iso: str = "", *, reference_index=None,
                                unfinished_ids=None, unfinished_error: str = "") -> bool:
    from src.kernel.db_errors import DB_ERRORS
    from src.domains.runtime.engine.archive_guard import runtime_archive_block_reason
    try:
        row = c.execute(
            "SELECT detached_from_scenes_at, COALESCE(engine_uid,'') "
            "FROM agent_runtimes WHERE id=?",
            (runtime_id,)).fetchone()
    except DB_ERRORS as e:
        log.warning(f"soft_archive_zombie_runtime: read runtime={runtime_id} failed: {e}")
        return False
    if not row:
        return False
    if row[0]:
        return False
    runtime_uid = str(row[1] or "") if len(row) > 1 else ""
    block = runtime_archive_block_reason(
        c, runtime_id, runtime_uid, index=reference_index,
        unfinished_ids=unfinished_ids, unfinished_error=unfinished_error)
    if block:
        log.warning(
            f"soft_archive_zombie_runtime: skip referenced runtime={runtime_id} reason={block}")
        return False
    stamp = now_iso or datetime.now(timezone.utc).isoformat()
    try:
        c.execute(
            "UPDATE agent_runtimes SET status='offline', detached_from_scenes_at=? "
            "WHERE id=?", (stamp, runtime_id))
    except DB_ERRORS as e:
        log.warning(f"soft_archive_zombie_runtime: mark runtime={runtime_id} failed: {e}")
        return False
    try:
        from src.domains.runtime.engine.backend_health import audit_lifecycle
        audit_lifecycle(c, runtime_id, runtime_name or "", "soft_archive",
                        {"detached_from_scenes_at": stamp})
    except Exception as e:
        log.debug(f"soft_archive audit skipped (runtime={runtime_id}): {e}")
    return True


def _detach_dead_engine_bindings() -> dict:
    import json as _json
    from datetime import datetime, timezone
    from src.domains.runtime.engine.health import parse_dt
    from src.kernel.session_manager import db, db_lock

    _detach_after = engine_detach_after_seconds()
    if _detach_after <= 0:
        return {"detached": 0, "disabled": True, "threshold_seconds": 0}

    from src.domains.runtime.engine.archive_guard import (
        load_archive_reference_index, find_scene_bindings, find_autopilot_tasks,
        unfinished_task_runtime_ids,
    )

    now = _time.time()
    cutoff_ts = now - _detach_after
    stats = {"detached": 0, "scenes_cleaned": 0, "audit_rows": 0}
    reference_index = load_archive_reference_index()

    with db_lock:
        c = db.cursor()
        try:
            c.execute(
                "SELECT id, name, last_seen_at, COALESCE(engine_uid,'') "
                "FROM agent_runtimes "
                "WHERE (detached_from_scenes_at='' OR detached_from_scenes_at IS NULL)")
            candidates = c.fetchall()
        except Exception as e:
            log.warning(f"_detach_dead_engine_bindings: query runtimes failed: {e}")
            return stats

        dead = []
        for rid, rname, last_seen, ruid in candidates:
            ts = parse_dt(last_seen)
            if ts is None or ts <= cutoff_ts:
                dead.append((rid, rname, ruid or ""))
        if not dead:
            return stats

        unfinished_ids, unfinished_error = unfinished_task_runtime_ids(
            c, [rid for rid, _rname, _ruid in dead])

        now_iso = datetime.now(timezone.utc).isoformat()
        for rid, rname, ruid in dead:
            bindings = find_scene_bindings(reference_index, rid, ruid)
            affected_tasks = find_autopilot_tasks(reference_index, rid, ruid)

            try:
                cleaned = cleanup_scene_engine_bindings([rid])
                stats["scenes_cleaned"] += cleaned
            except Exception as e:
                log.warning(f"_detach_dead_engine_bindings: cleanup runtime={rid} failed: {e}")
                continue

            for row_id, repo_key, scene_id, node_tag, before_ids in bindings:
                try:
                    c.execute(
                        "INSERT INTO scene_engine_detach_log "
                        "(scene_row_id, repo_key, scene_id, node_tag, runtime_id, runtime_name, "
                        "detached_at, reason, affected_autopilot_tasks) VALUES (?,?,?,?,?,?,?,?,?)",
                        (row_id, repo_key, scene_id, node_tag, rid, rname or "",
                         now_iso, "offline_timeout",
                         _json.dumps(affected_tasks, ensure_ascii=False)))
                    stats["audit_rows"] += 1
                except Exception as e:
                    log.warning(f"_detach_dead_engine_bindings: audit insert scene={row_id} failed: {e}")

            try:
                if soft_archive_zombie_runtime(
                        c, rid, rname or "", now_iso=now_iso,
                        reference_index=reference_index,
                        unfinished_ids=unfinished_ids,
                        unfinished_error=unfinished_error):
                    stats["detached"] += 1
            except Exception as e:
                log.warning(f"_detach_dead_engine_bindings: mark runtime={rid} failed: {e}")
        db.commit()

    if stats["detached"]:
        log.info(f"_detach_dead_engine_bindings: {stats} (threshold={_detach_after}s)")
    return stats

def _candidate_reject_reasons(m: dict, cfg: dict, agent_type: str = "",
                              *, tags: list[str] | None = None) -> list:
    reasons = []
    f = cfg.get("filters") or {}
    if not m.get("enabled", True):
        reasons.append("disabled")
    if f.get("only_installed") and not m.get("installed"):
        reasons.append("not_installed")
    if f.get("only_healthy") and not m.get("healthy"):
        reasons.append("healthy=0")
    if f.get("only_online") and not _health_ok(m):
        if (m.get("status") or "") != "online":
            reasons.append(f"status={m.get('status') or 'offline'}")
        else:
            reasons.append(f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s")
    if (m.get("credential_id") or 0) == 0:
        try:
            from src.domains.mgmt.public import is_known_engine_name
            if not is_known_engine_name(m.get("name") or ""):
                reasons.append("unknown_local_engine")
        except Exception:
            pass
    rid = m.get("runtime_id") or 0
    if rid and agent_type:
        if tags is None:
            try:
                db, lock = _db()
                with lock:
                    c = db.cursor()
                    c.execute("SELECT tag FROM engine_capabilities WHERE runtime_id=? AND enabled=1", (rid,))
                    tags = [r[0] for r in c.fetchall()]
            except Exception:
                tags = []
        if agent_type not in tags and "all" not in tags:
            reasons.append(f"tag_mismatch({','.join(tags) or 'none'})")
    if rid:
        try:
            from src.domains.runtime.engine.health_scorer import is_healthy as _score_ok
            if not _score_ok(rid):
                reasons.append("health_score_below_threshold")
        except Exception:
            pass
    return reasons

def explain_engine_selection(repo_key: str, agent_type: str, scene_id: str = "",
                             user_id: int = 0, issue_creator: str = "") -> dict:
    out = {"repo": _norm_repo(repo_key), "agent_type": agent_type, "scene_id": scene_id,
           "mode": "legacy", "binding_status": "", "bound_engine_ids": [],
           "bound_engine_uids": [], "candidates": [],
           "pool_engine_ids": "", "selected": None, "selected_scope": "",
           "selected_is_diagnostic": False,
           "org_semantics": "explicit-id/uid binding dispatches by engine identity; "
                            "org_id is a write-side availability scope, not a dispatch filter"}
    try:
        from src.domains.runtime.pipeline.event_pipeline import is_plugin_mode
        if is_plugin_mode():
            out["mode"] = "plugin"
    except Exception:
        pass
    cfg = load_engine_selection()
    repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    engine_ids, engine_uids = [], []
    if scene_id:
        try:
            from src.domains.mgmt.pipeline_config import get_scene_engine_binding
            _binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo, user_id=user_id)
            out["binding_status"] = (_binding or {}).get("status") or ""
            engine_ids = (_binding or {}).get("engine_ids") or []
            engine_uids = (_binding or {}).get("engine_uids") or []
        except Exception:
            engine_ids, engine_uids = [], []
    out["bound_engine_ids"] = list(engine_ids or [])
    out["bound_engine_uids"] = list(engine_uids or [])
    members: list[dict] = []
    repo_sets: dict = {}
    if engine_uids:
        members = _attach_loads(dedupe_engines(_engines_by_uids(list(engine_uids), repo, cfg)))
        out["bound_engine_ids"] = [m.get("runtime_id") for m in members if m.get("runtime_id")]
    elif engine_ids:
        members = _attach_loads(dedupe_engines(_engines_by_ids(list(engine_ids), repo, cfg, repo_sets)))
    if members:
        for m in members:
            out["candidates"].append({
                "runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
                "instance": engine_unique_key(m), "scope": m.get("scope") or "",
                "priority": m.get("priority"), "status": m.get("status") or "",
                "healthy": bool(m.get("healthy")), "installed": bool(m.get("installed")),
                "last_seen_at": m.get("last_seen_at") or "",
                "credential_id": m.get("credential_id") or 0,
                "load": m.get("load", 0),
                "reasons": _candidate_reject_reasons(m, cfg, agent_type),
            })
    if scene_id:
        out["pool_engine_ids"] = get_scene_pool_engine_ids(
            scene_id, agent_type, repo_key=repo_key, user_id=user_id, issue_creator=issue_creator)
    if members:
        sel_rid, sel_scope = _select_rid_from_members(
            _filter_by_tags(members, agent_type), cfg, repo_key, agent_type, scene_id,
            advance=False, log_members=members, repo_sets=repo_sets)
        out["selected"] = sel_rid
        out["selected_scope"] = sel_scope
        out["selected_is_diagnostic"] = out["mode"] != "legacy"
    return out

def _scene_binding_members(binding: dict, repo_key: str, cfg: dict) -> tuple:
    uids = (binding or {}).get("engine_uids") or []
    ids = (binding or {}).get("engine_ids") or []
    if uids:
        return (dedupe_engines(_engines_by_uids(uids, _norm_repo(repo_key), cfg)),
                [], list(uids))
    if ids:
        return (dedupe_engines(_engines_by_ids(list(ids), _norm_repo(repo_key), cfg)),
                list(ids), [])
    return [], [], []


def scene_binding_is_bound(scene_id: str, agent_type: str, repo_key: str = "",
                           user_id: int = 0, issue_creator: str = "") -> bool:
    if not scene_id:
        return False
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception:
        return False
    return (binding or {}).get("status") == "bound"


def private_repo_failure_reason(scene_id: str, agent_type: str,
                                repo_key: str = "", user_id: int = 0,
                                issue_creator: str = "") -> str:
    if not scene_id:
        return REASON_PRIVATE_REPO_UNBOUND
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    _sel_state: dict = {}
    try:
        sel = get_scene_engine_selector(scene_id, agent_type, repo_key=repo_key,
                                        user_id=user_id, state_out=_sel_state)
    except Exception as e:
        log.warning(f"private_repo_failure_reason: selector lookup failed "
                    f"scene={scene_id} agent={agent_type}: {e}")
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if _sel_state.get("query_failed"):
        log.warning(f"private_repo_failure_reason: selector query failed "
                    f"scene={scene_id} agent={agent_type}: {_sel_state.get('error')}")
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if sel and (sel.get("tags") or []):
        _matched, dropped = selector_candidate_engines(
            sel, agent_type, repo_key=repo_key, user_id=user_id,
            scene_id=scene_id, enforce_loop=True)
        return private_repo_dropped_reason(dropped)
    diag = scene_binding_stage(scene_id, agent_type, repo_key=repo_key,
                               user_id=user_id)
    if diag.get("reason_code"):
        return str(diag["reason_code"])
    if diag.get("stage") == "query_failed":
        return REASON_PRIVATE_REPO_UNAVAILABLE
    if diag.get("stage") == "private_repo_public_worker":
        return REASON_PRIVATE_REPO_PUBLIC_WORKER
    return REASON_PRIVATE_REPO_UNBOUND


def private_repo_scene_pool_ids(scene_id: str, agent_type: str, repo_key: str, *,
                                user_id: int = 0, issue_creator: str = ""
                                ) -> tuple[list[int], str, list[dict]]:
    if not repo_key or not repo_is_private(repo_key):
        return [], "", []
    _sel = None
    _sel_state: dict = {}
    if scene_id:
        try:
            _sel = get_scene_engine_selector(scene_id, agent_type,
                                             repo_key=repo_key, user_id=user_id,
                                             state_out=_sel_state)
        except Exception as _se:
            log.warning(f"private_repo_scene_pool_ids: selector lookup failed "
                        f"scene={scene_id}: {_se}")
            _sel_state["query_failed"] = True
    if _sel_state.get("query_failed"):
        log.warning(f"private_repo_scene_pool_ids: selector query failed "
                    f"scene={scene_id}: {_sel_state.get('error') or ''}")
        return [], REASON_PRIVATE_REPO_UNAVAILABLE, []
    if _sel and (_sel.get("tags") or []):
        _matched, _dropped = selector_candidate_engines(
            _sel, agent_type, repo_key=repo_key, user_id=user_id,
            scene_id=scene_id, enforce_loop=True)
        if _matched:
            return [m["runtime_id"] for m in _matched], "", _dropped
        return [], private_repo_dropped_reason(_dropped), _dropped
    import json as _json
    _src: dict = {}
    _pool = get_scene_pool_engine_ids(
        scene_id, agent_type, repo_key=repo_key, user_id=user_id,
        issue_creator=issue_creator, source_out=_src)
    if _pool:
        try:
            return [int(x) for x in _json.loads(_pool)], "", []
        except Exception as _pe:
            log.warning(f"private_repo_scene_pool_ids: pool parse failed "
                        f"repo={repo_key}: {_pe}")
            return [], REASON_PRIVATE_REPO_UNAVAILABLE, []
    return [], _src.get("private_repo_reason") or REASON_PRIVATE_REPO_UNBOUND, []


def scene_binding_stage(scene_id: str, agent_type: str, repo_key: str = "",
                        user_id: int = 0, issue_creator: str = "") -> dict:
    out = {"stage": "", "binding_status": "", "engine_ids": [], "engine_uids": [],
           "healthy_ids": [], "details": []}
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    if not scene_id:
        out["stage"] = "no_scene"
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNBOUND
        return out
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    cfg = load_engine_selection()
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key, user_id=user_id)
    except Exception as e:
        out["stage"] = "query_failed"
        out["error"] = str(e)[:200]
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNAVAILABLE
        return out
    if (binding or {}).get("query_failed"):
        out["stage"] = "query_failed"
        out["error"] = str((binding or {}).get("error") or "")[:200]
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNAVAILABLE
        return out
    binding = binding or {}
    out["binding_status"] = binding.get("status") or "no_scene"
    out["engine_ids"] = list(binding.get("engine_ids") or [])
    out["engine_uids"] = list(binding.get("engine_uids") or [])
    status = out["binding_status"]
    if status in ("no_scene", "no_node", "unbound"):
        out["stage"] = status
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNBOUND
        return out
    members, ids, uids = _scene_binding_members(binding, repo_key, cfg)
    out["engine_ids"] = ids
    out["engine_uids"] = uids
    if not members:
        out["stage"] = "deregistered"
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNAVAILABLE
        return out
    role_members = _filter_by_role(list(members), agent_type) or []
    if not role_members:
        out["stage"] = "tag_filtered"
        out["details"] = [
            {"runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
             "reason": f"tag_mismatch({','.join(_member_role_tags(m)) or 'none'})"}
            for m in members
        ]
        if _private_repo:
            out["reason_code"] = REASON_PRIVATE_REPO_UNAVAILABLE
        return out
    tmp_ratios: dict = {}
    if _tmp_headroom_guard_on():
        tmp_ratios = _tmp_used_ratios_by_credential(
            [m.get("credential_id") or 0 for m in role_members]) or {}
    scoped = _filter_by_tmp_headroom(_apply_filters(list(role_members), cfg), tmp_ratios)
    if scoped:
        healthy = _filter_by_health(scoped)
        healthy_ids = [m.get("runtime_id") for m in healthy if m.get("runtime_id")]
        if not healthy_ids:
            _best = _best_health_fallback(scoped)
            if _best is not None:
                healthy_ids = [_best]
        out["healthy_ids"] = healthy_ids
        return out
    claimable = _backend_claimable(role_members)
    details = []
    for m in role_members:
        if _backend_blocked(m, claimable):
            reason = "backend_unavailable"
        elif not m.get("enabled", True):
            reason = "disabled"
        elif not m.get("installed"):
            reason = "not_installed"
        elif not _health_ok(m):
            if (m.get("status") or "") != "online":
                reason = f"status={m.get('status') or 'offline'}"
            elif not m.get("healthy"):
                reason = "healthy=0"
            else:
                reason = f"stale_heartbeat>{_RUNTIME_STALE_SECONDS}s"
        else:
            reason = "tmp_headroom_exhausted"
        details.append({"runtime_id": m.get("runtime_id"), "name": m.get("name") or "",
                        "reason": reason})
    out["details"] = details
    if any(str(d.get("reason") or "").startswith("stale_heartbeat") for d in details):
        out["stage"] = "heartbeat"
    else:
        out["stage"] = "all_offline"
    if _private_repo:
        out["reason_code"] = REASON_PRIVATE_REPO_UNAVAILABLE
    return out


def scene_dispatch_failure_reason(scene_id: str, agent_type: str, repo_key: str = "",
                                  user_id: int = 0, issue_creator: str = "") -> str:
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    if not scene_id:
        if _private_repo:
            return (f"私有仓库 {repo_key} 未绑定 Loop 专属 workagent，禁止降级公共 worker"
                    f"（reason_code={REASON_PRIVATE_REPO_UNBOUND}, agent={agent_type}），请先为任务绑定场景并配置专属引擎")
        return f"场景未绑定引擎（scene=空, agent={agent_type}），请先为任务绑定场景"
    if repo_key:
        try:
            from src.domains.mgmt.pipeline_config import scene_exists_in_repo
            if not scene_exists_in_repo(scene_id, repo_key, user_id=user_id):
                _priv = (f"，私有仓库禁止降级公共 worker（reason_code={REASON_PRIVATE_REPO_UNBOUND}）"
                         if _private_repo else "")
                return (f"场景 {scene_id} 仓内不存在（仓库 {repo_key}，可能绑定了模板场景名"
                        f"而非仓内副本，Issue #541），请重新应用场景后再派发（agent={agent_type}，"
                        f"stage=no_scene{_priv}）")
        except Exception as _e:
            log.warning(f"scene_dispatch_failure_reason: repo existence check failed: {_e}")
    diag = scene_binding_stage(scene_id, agent_type, repo_key=repo_key,
                               user_id=user_id, issue_creator=issue_creator)
    stage = diag.get("stage") or ""
    ids = diag.get("engine_ids") or []
    uids = diag.get("engine_uids") or []
    _bind = ids or uids
    if stage == "query_failed":
        _priv = (f"，私有仓库禁止降级公共 worker（reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}）"
                 if _private_repo else "")
        return (f"场景引擎查询失败（scene={scene_id}, agent={agent_type}，"
                f"{diag.get('error') or 'unknown'}，stage=query_failed{_priv}），"
                f"严格模式下宁失败不派发（Issue #653），请检查数据库后重试")
    if stage == "no_scene":
        _priv = (f"，私有仓库禁止降级公共 worker（reason_code={REASON_PRIVATE_REPO_UNBOUND}）"
                 if _private_repo else "")
        return (f"场景配置不存在（scene={scene_id}, agent={agent_type}, stage=no_scene{_priv}），"
                f"请重新应用场景后再派发")
    if stage == "no_node":
        _priv = (f"，私有仓库禁止降级公共 worker（reason_code={REASON_PRIVATE_REPO_UNBOUND}）"
                 if _private_repo else "")
        return (f"场景 {scene_id} 无该 Agent 节点（agent={agent_type}, stage=no_node{_priv}），"
                f"请检查场景节点配置")
    if stage == "unbound":
        if _private_repo:
            return (f"私有仓库 {repo_key} 的 Loop 未绑定专属 workagent，禁止降级公共 worker"
                    f"（scene={scene_id}, agent={agent_type}, stage=unbound, "
                    f"reason_code={REASON_PRIVATE_REPO_UNBOUND}），请在场景中为该 Agent 配置专属引擎")
        return f"场景未绑定引擎（scene={scene_id}, agent={agent_type}, stage=unbound），请在场景中为该 Agent 配置引擎"
    if stage in ("private_repo_public_worker", "private_repo_unavailable"):
        _detail = "; ".join(
            f"{d.get('name') or '?'}(id={d.get('runtime_id')}):{d.get('reason')}"
            for d in (diag.get("details") or []))
        _stage_code = str(diag.get("reason_code") or "")
        if _stage_code not in (REASON_PRIVATE_REPO_PUBLIC_WORKER,
                               REASON_PRIVATE_REPO_UNAVAILABLE,
                               REASON_PRIVATE_REPO_UNBOUND):
            _stage_code = REASON_PRIVATE_REPO_PUBLIC_WORKER
        return (f"私有仓库 {repo_key} 的 Loop 绑定的引擎不含可用的已授权专属 workagent，"
                f"禁止降级公共 worker"
                f"（scene={scene_id}, agent={agent_type}, engines={_bind}, "
                f"stage={stage}, reason_code={_stage_code}；"
                f"{_detail or 'no dedicated engine'}），请改绑专属引擎后重试")
    if stage == "deregistered":
        _priv_code = (f", reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}"
                      if _private_repo else "")
        return (f"场景绑定的引擎已注销或不存在（scene={scene_id}, agent={agent_type}, "
f"engines={_bind}，stage=deregistered{_priv_code}），请检查引擎注册状态后重新配置（Issue #653）")
    if stage == "tag_filtered":
        _detail = "; ".join(
            f"{d.get('name') or '?'}(id={d.get('runtime_id')}):{d.get('reason')}"
            for d in (diag.get("details") or []))
        _priv_code = (f", reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}"
                      if _private_repo else "")
        return (f"场景绑定的引擎均不具备角色 '{agent_type}' 的能力标签"
                f"（scene={scene_id}, agent={agent_type}, engines={_bind}, stage=tag_filtered{_priv_code}；"
                f"{_detail or 'no capability tags'}），请在场景中改绑具备该角色能力的引擎")
    if stage in ("heartbeat", "all_offline"):
        _detail = "; ".join(
            f"{d.get('name') or '?'}(id={d.get('runtime_id')}):{d.get('reason')}"
            for d in (diag.get("details") or []))
        _priv_code = (f", reason_code={REASON_PRIVATE_REPO_UNAVAILABLE}"
                      if _private_repo else "")
        _reason = (f"场景绑定的引擎全部离线（scene={scene_id}, agent={agent_type}, engines={_bind}, "
                   f"stage={stage}{_priv_code}；{_detail or 'no healthy engine'}），请检查引擎在线状态与心跳"
                   f"（可与 /engine-status 的 reachability 互证）")
        try:
            from src.domains.runtime.engine.dispatch_decision import (
                build_dispatch_failure_detail, format_dispatch_failure_reason)
            if ids:
                _fdd = format_dispatch_failure_reason(
                    build_dispatch_failure_detail(
                        list(ids), scene_id=scene_id, agent_type=agent_type))
                if _fdd:
                    _reason = f"{_reason}；{_fdd}"
        except Exception as _de:
            log.warning(f"scene_dispatch_failure_reason: detail build failed: {_de}")
        return _reason
    return (f"场景绑定的引擎当前无可用候选（scene={scene_id}, agent={agent_type}, "
            f"engines={_bind}, stage={stage or 'unknown'}），请检查引擎在线状态")

from src.kernel.repo_key import repo_key_in_params

def _decision_log(event: str, **fields) -> None:
    try:
        payload = {"event": event}
        payload.update(fields)
        log.info("engine_select_decision " + json.dumps(payload, ensure_ascii=False, default=str))
    except Exception:
        pass

def _merge_duplicate_engine_rows_locked(credential_id: int, c, commit: bool) -> dict:
    rid_map = {}
    try:
        rows = c.execute(
            "SELECT id, lower(name), tags_user_set FROM agent_runtimes WHERE credential_id=?",
            (credential_id,)).fetchall()
    except Exception as _e:
        log.warning(f"merge_duplicate_engine_rows: query failed: {_e}")
        return rid_map
    _uid_ready = False
    try:
        from src.domains.runtime.engine.refs_reconcile import columns_exist as _columns_exist
        _uid_ready = (_columns_exist(c, "agent_runtimes", ("engine_uid",))
                      and _columns_exist(c, "engine_capabilities", ("engine_uid",)))
    except Exception:
        _uid_ready = False
    groups = {}
    for rid, lname, tus in rows:
        groups.setdefault(lname, []).append((rid, tus or 0))
    replaced_ids = []
    for lname, items in groups.items():
        if len(items) < 2:
            continue
        items_sorted = sorted(items, key=lambda x: x[0])
        surviving = items_sorted[-1][0]
        replaced = [rid for rid, _ in items_sorted[:-1]]
        try:
            has_cap = c.execute(
                "SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1",
                (surviving,)).fetchone()
            if not has_cap:
                for rid in replaced:
                    cap = c.execute(
                        "SELECT 1 FROM engine_capabilities WHERE runtime_id=? LIMIT 1",
                        (rid,)).fetchone()
                    if cap:
                        if _uid_ready:
                            c.execute(
                                "UPDATE engine_capabilities SET runtime_id=?, "
                                "engine_uid=(SELECT engine_uid FROM agent_runtimes WHERE id=?), "
                                "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?",
                                (surviving, surviving, rid))
                        else:
                            c.execute(
                                "UPDATE engine_capabilities SET runtime_id=?, "
                                "updated_at=CURRENT_TIMESTAMP WHERE runtime_id=?",
                                (surviving, rid))
                        break
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: migrate capabilities failed: {_e}")
        try:
            if items_sorted[-1][1] == 0 and any(tus for _, tus in items_sorted[:-1]):
                c.execute("UPDATE agent_runtimes SET tags_user_set=1 WHERE id=?", (surviving,))
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: inherit tags_user_set failed: {_e}")
        for rid in replaced:
            rid_map[rid] = surviving
        replaced_ids.extend(replaced)
    if replaced_ids:
        _ph = ",".join("?" * len(replaced_ids))
        try:
            c.execute(f"DELETE FROM engine_capabilities WHERE runtime_id IN ({_ph})", replaced_ids)
            c.execute(f"DELETE FROM agent_runtimes WHERE id IN ({_ph})", replaced_ids)
        except Exception as _e:
            log.warning(f"merge_duplicate_engine_rows: delete replaced rows failed: {_e}")
        if commit:
            db.commit()
    log_engine_rows_merged(rid_map, credential_id, reason="register-merge")
    return rid_map


def remap_scene_engine_bindings(rid_map: dict, commit: bool = True) -> int:
    if not rid_map:
        return 0
    import json as _json
    from datetime import datetime, timezone
    from src.kernel.session_manager import db, db_lock
    changed_rows = []
    with db_lock:
        c = db.cursor()
        try:
            from src.domains.mgmt import public as _mgmt_scene_rm
            rows = _mgmt_scene_rm.list_active_scene_nodes()
        except Exception as _e:
            log.warning(f"remap_scene_engine_bindings: query scenes failed: {_e}")
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for row_id, nodes_str in rows:
            try:
                nodes = _json.loads(nodes_str or "[]") if nodes_str else []
            except Exception:
                continue
            changed = False
            for node in nodes:
                eids = node.get("engine_runtime_ids") or []
                if not eids:
                    continue
                new_eids = [rid_map.get(eid, eid) for eid in eids]
                if new_eids != eids:
                    node["engine_runtime_ids"] = new_eids
                    changed = True
            if changed:
                try:
                    from src.domains.runtime.engine.scene_nodes_write import (
                        write_scene_nodes as _wsn_rm, content_hash as _ch_rm)
                    _rc_rm = _wsn_rm(_json.dumps(nodes, ensure_ascii=False), row_id,
                                     _ch_rm(nodes_str or ""), c, now, log)
                    if _rc_rm in ("updated", "local", "skipped"):
                        changed_rows.append(row_id)
                    elif _rc_rm == "mismatch":
                        log.warning(f"remap_scene_engine_bindings: scene {row_id} "
                                    f"changed concurrently, transform skipped")
                    else:
                        log.warning(f"remap_scene_engine_bindings: scene {row_id} "
                                    f"lib write failed, intent queued for retry")
                except Exception as _e:
                    log.warning(f"remap_scene_engine_bindings: update scene {row_id} failed: {_e}")
        if commit:
            db.commit()
    return len(changed_rows)

def remap_autopilot_engine_ids(rid_map: dict, on_parse_skip=None, commit: bool = True) -> int:
    if not rid_map:
        return 0
    import json as _json
    from src.domains.mgmt import public as _mg_at_pub
    from src.kernel.domain_read import mgmt_lib as _mgmt_lib_at
    _mg_at = _mgmt_lib_at(foreign_only=True)
    changed = 0
    parse_skipped = 0
    for tid, eids_str in _mg_at_pub.list_autopilot_engine_ids_nonempty():
        try:
            eids = _json.loads(eids_str) if eids_str else []
        except Exception:
            parse_skipped += 1
            continue
        if not isinstance(eids, list):
            continue
        new_eids = [rid_map.get(eid, eid) for eid in eids]
        if new_eids != eids:
            _new_json = _json.dumps(new_eids)
            if _mg_at is not None:
                try:
                    import hashlib as _hl_at
                    from src.kernel import cross_write as _xw_at
                    _sig_at = _hl_at.sha1(_new_json.encode("utf-8")).hexdigest()[:12]
                    _res_at = _xw_at.submit(
                        "mgmt", "autopilot_engine_ids_set",
                        _xw_at.unique_key(f"autopilot-eids:{tid}:{_sig_at}"),
                        {"task_id": int(tid), "engine_runtime_ids": _new_json},
                        lambda t=tid, j=_new_json: _mg_at.set_autopilot_engine_ids(int(t), j))
                    if _res_at.get("status") == "failed":
                        log.warning(f"autopilot remap task {tid} queued for retry: "
                                    f"{_res_at.get('error')}")
                    else:
                        changed += 1
                except Exception as _e_at:
                    log.warning(f"autopilot remap task {tid} lib path failed, "
                                f"fallback to owner primitive: {_e_at}")
                    _mg_at_pub.set_autopilot_engine_ids_any(int(tid), _new_json, commit=commit)
                    changed += 1
            else:
                _mg_at_pub.set_autopilot_engine_ids_any(int(tid), _new_json, commit=commit)
                changed += 1
    if parse_skipped:
        _payload = {"event": "autopilot_engine_ids_parse_skipped", "count": parse_skipped}
        if on_parse_skip is not None:
            try:
                on_parse_skip(parse_skipped)
            except Exception as _e_sink:
                log.warning(f"autopilot remap: parse-skip sink failed: {_e_sink} "
                            f"(count={parse_skipped})")
        else:
            log.warning(_json.dumps(_payload, ensure_ascii=False))
    return changed


_remap_autopilot_engine_ids = remap_autopilot_engine_ids


def remap_engine_references(rid_map: dict, cid: int = 0, reason: str = "engine_row_replaced") -> dict:
    if not rid_map:
        return {}
    import json as _json
    from src.kernel.session_manager import db, db_lock
    stats = {"scenes": 0, "autopilot_tasks": 0, "devops_agent_session": 0,
             "chat_agent_session": 0, "agent_type": 0, "agent_type_runtime_pool": 0}
    old_ids = list(rid_map.keys())
    _ph = ",".join("?" * len(old_ids))
    with db_lock:
        c = db.cursor()
        try:
            stats["scenes"] = remap_scene_engine_bindings(rid_map)
        except Exception as _e:
            log.warning(f"remap_engine_references: remap scenes failed: {_e}")
        try:
            stats["autopilot_tasks"] = remap_autopilot_engine_ids(rid_map)
        except Exception as _e:
            log.warning(f"remap_engine_references: remap autopilot_tasks failed: {_e}")
        for table, col in (("devops_agent_session", "runtime_id"),
                           ("chat_agent_session", "runtime_id"),
                           ("agent_type", "default_runtime_id"),
                           ("agent_type_runtime_pool", "runtime_id")):
            try:
                case = "CASE " + " ".join(
                    f"WHEN {col}={old} THEN {new}" for old, new in rid_map.items()) + f" ELSE {col} END"
                c.execute(f"UPDATE {table} SET {col}={case} WHERE {col} IN ({_ph})", old_ids)
                stats[table] = c.rowcount if c.rowcount and c.rowcount > 0 else 0
            except Exception as _e:
                log.warning(f"remap_engine_references: remap {table}.{col} failed: {_e}")
        db.commit()
    event = {"event": "engine_reference_remap", "credential_id": cid, "reason": reason,
             "engines_affected": len(rid_map), "id_mapping": {str(k): v for k, v in rid_map.items()},
             **stats}
    log.info("engine_change_event: " + _json.dumps(event, ensure_ascii=False))
    return stats


def get_scene_bound_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                               user_id: int = 0, issue_creator: str = "") -> list:
    if not scene_id:
        return []
    _repo = _norm_repo(repo_key)
    if not user_id:
        user_id = _repo_user_id(repo_key, issue_creator=issue_creator)
    try:
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        _binding = get_scene_engine_binding(
            scene_id, agent_type, repo_key=repo_key, user_id=user_id) or {}
    except Exception as _e:
        log.warning(f"get_scene_bound_engine_ids: binding lookup failed scene={scene_id}: {_e}")
        return []
    _uids = _binding.get("engine_uids") or []
    _ids = _binding.get("engine_ids") or []
    _private_repo = bool(repo_key and repo_is_private(repo_key))
    if _uids:
        try:
            _members = dedupe_engines(
                _engines_by_uids(_uids, _repo, load_engine_selection()))
            if _private_repo:
                _members, _, _ = private_repo_guard(
                    _members, repo_key, user_id=user_id)
            return [int(m["runtime_id"]) for m in _members if m.get("runtime_id")]
        except Exception:
            return []
    if _private_repo and _ids:
        try:
            _members = dedupe_engines(
                _engines_by_ids([int(x) for x in _ids if x], _repo,
                                load_engine_selection()))
            _members, _, _ = private_repo_guard(
                _members, repo_key, user_id=user_id)
            return [int(m["runtime_id"]) for m in _members if m.get("runtime_id")]
        except Exception:
            return []
    return [int(x) for x in _ids if x]


def scene_transient_retry_engine_ids(scene_id: str, agent_type: str, repo_key: str = "",
                                     user_id: int = 0, issue_creator: str = "") -> list:
    _ids = get_scene_bound_engine_ids(
        scene_id, agent_type, repo_key=repo_key, user_id=user_id,
        issue_creator=issue_creator)
    if not _ids:
        return []
    try:
        from src.domains.runtime.engine import service as _svc
        with _svc.db_lock:
            _buckets = _svc._classify_pool_unreachable_reasons(
                _svc._rt_db.cursor(), _ids, agent_type or "",
                repo_key=repo_key or "", task_user_id=user_id or 0)
    except Exception as _e:
        log.warning(f"scene_transient_retry_engine_ids: classify failed scene={scene_id}: {_e}")
        return []
    if any(_buckets.get(_k) for _k in _svc._DISPATCH_TRANSIENT_BUCKETS):
        return _ids
    return []


def resolve_transient_retry_pool_ids_json(scene_id: str, agent_type: str, *,
                                          repo_key: str = "", user_id: int = 0,
                                          issue_creator: str = "", scene_missing: bool = False,
                                          log_prefix: str = "") -> str | None:
    if scene_missing or not scene_id:
        return None
    try:
        _ids = scene_transient_retry_engine_ids(
            scene_id, agent_type, repo_key=repo_key,
            user_id=user_id, issue_creator=issue_creator)
    except Exception as _e:
        log.warning(f"{log_prefix} scene transient retry resolve failed: {_e}")
        return None
    if not _ids:
        return None
    log.warning(f"{log_prefix} scene={scene_id} agent={agent_type} binding all "
                f"transiently unreachable, enqueue for retry ids={_ids} (Issue #5098)")
    return json.dumps(_ids)


def resolve_transient_dispatch_retry_5098(engine_id, pool_engine_ids, scene_id,
                                          agent_type, repo_key="", user_id=0,
                                          scene_missing=False, log_prefix=""):
    if pool_engine_ids is not None:
        return engine_id, pool_engine_ids
    try:
        _retry_json = resolve_transient_retry_pool_ids_json(
            scene_id or "", agent_type, repo_key=repo_key, user_id=user_id,
            scene_missing=scene_missing, log_prefix=log_prefix)
    except Exception as _e:
        log.warning(f"{log_prefix} scene transient retry resolve failed: {_e}")
        return engine_id, pool_engine_ids
    if not _retry_json:
        return engine_id, pool_engine_ids
    if engine_id is None:
        try:
            _ids = json.loads(_retry_json)
            engine_id = int(_ids[0]) if _ids else 0
        except Exception:
            engine_id = 0
    return engine_id, _retry_json
