from __future__ import annotations

import os
import threading
import time

from src.kernel.config import log

NO_BINDING = "no_binding"
BOUND = "bound"
PARTIAL = "partial"
UNBOUND = "unbound"

# 派发前绑定全失效 → 快速失败窗口（Spec：60–120s，默认 120s）。仅对「声明了绑定
# 但全部解析不到实例」生效；不影响 #5360 的 unclaimed 宽限与 900s 安全网。
_FAST_FAIL_DEFAULT = 120
_FAST_FAIL_MIN = 60
_FAST_FAIL_MAX = 900
_FAST_FAIL_ENV = "BINDING_FAST_FAIL_SECONDS"

# 连续 N 次 unclaimed 的「留证」阈值（Spec 默认 3）。仅用于告警/WARNING 留痕，
# 提示人工改绑或扩池；env 名保留兼容。
_DEGRADE_DEFAULT = 3
_DEGRADE_ENV = "BINDING_UNCLAIMED_DEGRADE_THRESHOLD"

# 周期巡检告警（Issue #6683）：emit 语义为「状态边沿触发 + 24h 同键静默」，
# 稳态只输出每轮一行汇总；跨副本经 cleanup._ReplicaLock（MySQL GET_LOCK）单发。
# 三个数值均为临时工程占位（非 measured），env 可覆盖；定案证据缺口见
# docs/issue-5469/pending-values.md。
_SWEEP_ALERT_WINDOW_ENV = "BINDING_SWEEP_ALERT_WINDOW"
_SWEEP_ALERT_TTL_ENV = "BINDING_SWEEP_ALERT_TTL"
_SWEEP_MAX_KEYS_ENV = "BINDING_SWEEP_MAX_KEYS"
_SWEEP_INTERVAL_ENV = "BINDING_HEALTH_SWEEP_INTERVAL"

# 同键静默期：一次 emit 后 24h 内同键不再重发明细（Issue #6683 验收：
# 无变化时同一 (repo, scene, agent) 24h 内 emit ≤ 1 条）。
_SWEEP_SILENCE_SECONDS = 86400

# key -> {"phase": "unbound"|"recovered", "first_seen": float,
#         "last_emit": float, "count": int, "suppressed": int}
_sweep_state: dict = {}
# 容量/TTL 淘汰后的 last_emit 影子记录：重建键仍落在静默期内则继续静默，
# 不得因淘汰按「首见」重发。
_sweep_evicted: dict = {}
_sweep_lock = threading.Lock()
_sweep_last_at = 0.0

# 绑定健康 unbound/fast_fail 两计数；注册失败降级 None 不阻断判定路径。
_BINDING_HEALTH_ANCHOR = "_grape_runtime_binding_health_total"


def _obs_counter(anchor: str, name: str, doc: str, labels=None):
    from src.domains.insight import public as _obs_public
    _reg = _obs_public.prometheus_registry()
    _existing = getattr(_reg, anchor, None)
    if _existing is not None:
        return _existing
    from prometheus_client import Counter
    _counter = Counter(name, doc, labels or [], registry=_reg)
    try:
        setattr(_reg, anchor, _counter)
    except Exception:  # noqa: BLE001
        pass
    return _counter


_binding_health_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _binding_health_total = _obs_counter(
        _BINDING_HEALTH_ANCHOR,
        "grape_runtime_binding_health_total",
        "scene binding health outcomes: "
        "unbound/fast_fail/unbound_new/unbound_stable/unbound_recovered",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _binding_health_total = None
    log.warning(f"binding health counter unavailable: {type(_e).__name__}: {_e}")


def metrics_binding_inc(outcome: str) -> None:
    if _binding_health_total is not None:
        try:
            _binding_health_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name, "")
    txt = str(raw).strip()
    if not txt:
        return default
    try:
        val = int(txt)
    except (TypeError, ValueError):
        log.warning(f"{name}={txt!r} 非法（须为整数），回落默认 {default}")
        return default
    if val < lo or val > hi:
        log.warning(f"{name}={val} 越界（允许 {lo}..{hi}），回落默认 {default}")
        return default
    return val


def fast_fail_seconds() -> int:
    return _int_env(_FAST_FAIL_ENV, _FAST_FAIL_DEFAULT, _FAST_FAIL_MIN, _FAST_FAIL_MAX)


def unclaimed_evidence_threshold() -> int:
    """连续 unclaimed 留证阈值（仅用于 WARNING 归因留痕）。"""
    return _int_env(_DEGRADE_ENV, _DEGRADE_DEFAULT, 1, 100)


# <undecided: 窗口语义已在 #6683 改为「同键最短重述间隔 = max(配置值, 巡检间隔)」，
# 实际重述由状态机 24h 静默判定；数值定案仍缺测量证据，见
# docs/issue-5469/pending-values.md>
def sweep_alert_window() -> int:
    cfg = _int_env(_SWEEP_ALERT_WINDOW_ENV, 300, 60, 3600)
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    return max(cfg, interval)


# <undecided: TTL 语义已在 #6683 改为「淘汰前同键静默驻留时长」，默认对齐 24h
# 静默期；数值定案仍缺测量证据，见 docs/issue-5469/pending-values.md>
def sweep_alert_ttl() -> int:
    return _int_env(_SWEEP_ALERT_TTL_ENV, 86400, 600, 604800)


def sweep_max_keys() -> int:
    return _int_env(_SWEEP_MAX_KEYS_ENV, 512, 32, 8192)


def classify_binding(declared_count: int, resolved_count: int) -> str:
    if int(declared_count or 0) <= 0:
        return NO_BINDING
    if int(resolved_count or 0) <= 0:
        metrics_binding_inc("unbound")
        return UNBOUND
    if int(resolved_count) < int(declared_count):
        return PARTIAL
    return BOUND


def scene_binding_state(scene_id: str, agent_type: str, repo_key: str = "",
                        user_id: int = 0) -> dict:
    out = {"scene_id": scene_id or "", "agent_type": agent_type or "",
           "status": "", "declared_count": 0, "resolved_count": 0,
           "declared_uids": [], "declared_ids": [], "resolved_ids": [],
           "unresolved_uids": [], "unresolved_ids": [], "error": ""}
    if not scene_id or not agent_type:
        out["status"] = NO_BINDING
        return out
    try:
        from src.api.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key,
                                           user_id=user_id) or {}
    except Exception as e:  # noqa: BLE001 - 读取失败交回调用方走原路径
        out["error"] = str(e)
        log.warning(f"binding_health: scene binding read failed scene={scene_id} "
                    f"agent={agent_type}: {e}")
        return out
    if binding.get("status") in ("no_scene", "no_node", "unbound", None):
        out["status"] = NO_BINDING
        return out
    uids = [str(u).strip().lower() for u in (binding.get("engine_uids") or [])
            if str(u or "").strip()]
    ids: list[int] = []
    for x in (binding.get("engine_ids") or []):
        try:
            xi = int(x)
        except (TypeError, ValueError):
            continue
        if xi > 0:
            ids.append(xi)
    # uid 优先（读侧权威），存量 id 节点回落 id
    try:
        from src.domains.runtime.engine.engine_select import (
            _engines_by_ids, _engines_by_uids, _norm_repo, load_engine_selection,
        )
        cfg = load_engine_selection()
        repo = _norm_repo(repo_key)
        if uids:
            out["declared_uids"] = uids
            members = _engines_by_uids(uids, repo, cfg) or []
            found_uids = {str(m.get("engine_uid") or "").strip().lower()
                          for m in members if m.get("engine_uid")}
            out["resolved_ids"] = [int(m["runtime_id"]) for m in members if m.get("runtime_id")]
            out["unresolved_uids"] = [u for u in uids if u not in found_uids]
        else:
            out["declared_ids"] = ids
            members = _engines_by_ids(ids, repo, cfg) or []
            found_ids = {int(m["runtime_id"]) for m in members if m.get("runtime_id")}
            out["resolved_ids"] = sorted(found_ids)
            out["unresolved_ids"] = [i for i in ids if i not in found_ids]
    except Exception as e:  # noqa: BLE001 - 解析失败不判死（交回原链路）
        out["error"] = str(e)
        log.warning(f"binding_health: resolve scene instances failed scene={scene_id} "
                    f"agent={agent_type}: {e}")
        return out
    out["declared_count"] = len(uids) if uids else len(ids)
    out["resolved_count"] = len(out["resolved_ids"])
    out["status"] = classify_binding(out["declared_count"], out["resolved_count"])
    return out


def unbound_fast_fail_reason(state: dict, repo_key: str = "") -> str:
    metrics_binding_inc("fast_fail")
    scene_id = (state or {}).get("scene_id") or ""
    agent_type = (state or {}).get("agent_type") or ""
    uids = (state or {}).get("declared_uids") or []
    ids = (state or {}).get("declared_ids") or []
    bound = f"uids={uids}" if uids else f"ids={ids}"
    where = f"scene={scene_id}, agent={agent_type}" + (f", repo={repo_key}" if repo_key else "")
    return (f"[unbound] 场景绑定的引擎实例全部解析不到（{where}, {bound}）；"
            f"绑定已失效，需重新绑定引擎。任务快速失败，不再等待 900s 安全网"
            f"（Issue #5512）")


def _prune_sweep_state(now: float) -> None:
    ttl = sweep_alert_ttl()
    stale = [k for k, v in _sweep_state.items()
             if now - float(v.get("last_emit") or 0) > ttl]
    for k in stale:
        _sweep_evicted[k] = float(_sweep_state[k].get("last_emit") or 0)
        _sweep_state.pop(k, None)
    # 影子记录只在静默期内有意义；超期即可彻底遗忘。
    expired = [k for k, v in _sweep_evicted.items()
               if now - float(v) > _SWEEP_SILENCE_SECONDS]
    for k in expired:
        _sweep_evicted.pop(k, None)
    # 容量超限：淘汰最旧的一半，活性态降级为影子记录（静默期判定不失效）。
    overflow = sorted(_sweep_state.items(),
                      key=lambda kv: float(kv[1].get("last_emit") or 0))
    if len(_sweep_state) > sweep_max_keys():
        for k, _v in overflow[:len(overflow) // 2]:
            _sweep_evicted[k] = float(_sweep_state[k].get("last_emit") or 0)
            _sweep_state.pop(k, None)
    if len(_sweep_evicted) > sweep_max_keys():
        stale_ev = sorted(_sweep_evicted.items(), key=lambda kv: float(kv[1]))
        for k, _v in stale_ev[:len(stale_ev) // 2]:
            _sweep_evicted.pop(k, None)


def alert_binding_unbound(repo_key: str, scene_id: str, agent_type: str,
                          state: dict) -> dict:
    """边沿触发：首见 / 恢复后再现 / 静默期满才 emit 明细，其余仅累计 suppressed。"""
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _sweep_lock:
        _prune_sweep_state(now)
        st = _sweep_state.get(key)
        if st is not None:
            prior_phase = str(st.get("phase") or UNBOUND)
            prior_emit = float(st.get("last_emit") or 0)
        elif key in _sweep_evicted:
            prior_phase = UNBOUND
            prior_emit = float(_sweep_evicted.get(key) or 0)
        else:
            prior_phase = ""
            prior_emit = 0.0
        if st is None:
            st = {"phase": UNBOUND, "first_seen": now, "last_emit": 0.0,
                  "count": 0, "suppressed": 0}
            _sweep_state[key] = st
        st["count"] = int(st.get("count") or 0) + 1
        st["phase"] = UNBOUND
        total = int(st["count"])
        if prior_phase != UNBOUND or now - prior_emit >= _SWEEP_SILENCE_SECONDS:
            emitted = True
            suppressed = 0
            st["suppressed"] = 0
            st["last_emit"] = now
            metrics_binding_inc("unbound_recovered" if prior_phase == "recovered"
                                else "unbound_new")
        else:
            emitted = False
            st["suppressed"] = int(st.get("suppressed") or 0) + 1
            suppressed = int(st["suppressed"])
            metrics_binding_inc("unbound_stable")
    if emitted:
        log.warning(
            f"[binding_health] unbound + (Issue #5512): scene={scene_id} repo={repo_key} "
            f"agent={agent_type} declared={state.get('declared_count')} "
            f"resolved={state.get('resolved_count')} "
            f"uids={state.get('unresolved_uids')} ids={state.get('unresolved_ids')} "
            f"suppressed={suppressed} total_count={total}")
    return {"emitted": emitted, "suppressed": suppressed, "total_count": total}


def alert_binding_recovered(repo_key: str, scene_id: str, agent_type: str) -> dict:
    """unbound → bound 边沿：输出一行 `-` diff，之后同键再现按恢复后再现 emit。"""
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _sweep_lock:
        st = _sweep_state.get(key)
        if st is None or str(st.get("phase")) != UNBOUND:
            return {"emitted": False}
        duration = now - float(st.get("first_seen") or now)
        st["phase"] = "recovered"
        st["last_emit"] = now
        st["suppressed"] = 0
        metrics_binding_inc("unbound_recovered")
    log.warning(
        f"[binding_health] recovered - (Issue #5512): scene={scene_id} "
        f"repo={repo_key} agent={agent_type} unbound_duration={duration:.0f}s")
    return {"emitted": True}


def sweep_scene_binding_health(force: bool = False) -> dict:
    global _sweep_last_at
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    now = time.time()
    if not force and (now - _sweep_last_at) < interval:
        return {"skipped": True, "unbound": 0, "scenes": 0}
    _sweep_last_at = now
    import json as _json
    stats = {"skipped": False, "scenes": 0, "unbound": 0, "new": 0, "recovered": 0,
             "stable": 0, "alerts": 0, "suppressed": 0, "held": True, "error": ""}
    from src.domains.runtime.public import node_agent_role
    try:
        from src.domains.mgmt import public as _mgmt_public
        rows = _mgmt_public.list_active_scene_bindings()
    except Exception as e:  # noqa: BLE001 - 巡检失败不阻断 reap 主链路
        stats["error"] = str(e)
        log.warning(f"binding_health sweep: load scenes failed: {e}")
        return stats
    # 跨副本单发（Issue #6683）：仅持锁副本产出明细与汇总行；未持锁副本静默且
    # 不递增计数。锁基础设施异常按 _ReplicaLock 既有语义 fail-open 放行。
    from src.domains.runtime.engine import cleanup as _cleanup
    _lock = _cleanup._ReplicaLock("grape:sweeper:binding-health")
    try:
        held = _lock.acquire()
    except Exception as _le:  # noqa: BLE001
        log.debug(f"binding_health sweep lock unavailable: {_le}")
        held = True
    stats["held"] = bool(held)
    if not held:
        stats["skipped"] = True
        return stats
    try:
        return _sweep_round(rows, _json, node_agent_role, stats)
    finally:
        try:
            _lock.release()
        except Exception as _re:  # noqa: BLE001
            log.debug(f"binding_health sweep lock release failed: {_re}")


def _sweep_round(rows, _json, node_agent_role, stats: dict) -> dict:
    seen = set()
    for _row in rows:
        try:
            _rid, repo_key, scene_id, nodes_json = _row
        except (TypeError, ValueError):
            continue
        try:
            nodes = _json.loads(nodes_json or "[]")
        except Exception:
            continue
        if not isinstance(nodes, list):
            continue
        for n in nodes:
            if not isinstance(n, dict):
                continue
            tag = node_agent_role(n)
            if not tag:
                continue
            if n.get("enabled") is False:
                continue
            uids = n.get("engine_runtime_uids") or []
            ids = n.get("engine_runtime_ids") or []
            if not uids and not ids:
                continue
            # 键序与 alert_binding_unbound 一致（repo, scene, agent），恢复边沿按同一键比对
            key = (repo_key or "", scene_id or "", str(tag))
            if key in seen:
                continue
            seen.add(key)
            stats["scenes"] += 1
            state = scene_binding_state(scene_id, str(tag), repo_key=repo_key or "")
            if state.get("error"):
                continue
            if state.get("status") == UNBOUND:
                stats["unbound"] += 1
                res = alert_binding_unbound(repo_key or "", scene_id or "", str(tag), state)
                if res.get("emitted"):
                    stats["alerts"] += 1
                    stats["new"] += 1
                else:
                    stats["stable"] += 1
                    stats["suppressed"] += 1
    # 恢复边沿：上一轮 unbound、本轮不在 unbound 集合中的键输出 `-` diff。
    with _sweep_lock:
        gone = [k for k, v in _sweep_state.items()
                if str(v.get("phase")) == UNBOUND and k not in seen]
    for repo_key, scene_id, agent_type in gone:
        res = alert_binding_recovered(repo_key, scene_id, agent_type)
        if res.get("emitted"):
            stats["recovered"] += 1
    if stats["unbound"] or stats["recovered"]:
        samples = "; ".join(
            f"scene={k[1]} repo={k[0]} agent={k[2]}"
            for k in list(seen)[:3]) or "n/a"
        log.warning(f"binding_health sweep: {stats['unbound']} unbound key(s) "
                    f"new={stats['new']} recovered={stats['recovered']} "
                    f"stable={stats['stable']} emitted={stats['alerts']} "
                    f"suppressed={stats['suppressed']} (Issue #5512) "
                    f"samples=[{samples}]")
    return stats