from __future__ import annotations

import contextlib
import json
import os
import threading
import time

from src.kernel.config import log

NO_BINDING = "no_binding"
BOUND = "bound"
PARTIAL = "partial"
UNBOUND = "unbound"
RECOVERED = "recovered"

_FAST_FAIL_DEFAULT = 120
_FAST_FAIL_MIN = 60
_FAST_FAIL_MAX = 900
_FAST_FAIL_ENV = "BINDING_FAST_FAIL_SECONDS"

_DEGRADE_DEFAULT = 3
_DEGRADE_ENV = "BINDING_UNCLAIMED_DEGRADE_THRESHOLD"

_SWEEP_ALERT_WINDOW_ENV = "BINDING_SWEEP_ALERT_WINDOW"
_SWEEP_MAX_KEYS_ENV = "BINDING_SWEEP_MAX_KEYS"
_SWEEP_INTERVAL_ENV = "BINDING_HEALTH_SWEEP_INTERVAL"

_SWEEP_SILENCE_SECONDS = 86400

_SHARED_STATE_META_KEY = "binding_health_sweep_state"
_STATE_KEY_SEP = "\x1f"

_sweep_state: dict = {}
_sweep_evicted: dict = {}
_sweep_lock = threading.Lock()
_sweep_last_at = 0.0
_sweep_tls = threading.local()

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
    except Exception:
        pass
    return _counter


_binding_health_total = None
try:
    _binding_health_total = _obs_counter(
        _BINDING_HEALTH_ANCHOR,
        "grape_runtime_binding_health_total",
        "scene binding health outcomes: "
        "unbound/fast_fail/unbound_new/unbound_reemit/unbound_stable/"
        "unbound_reappear/unbound_recovered/unbound_not_holder",
        ["outcome"])
except Exception as _e:
    _binding_health_total = None
    log.warning(f"binding health counter unavailable: {type(_e).__name__}: {_e}")


def metrics_binding_inc(outcome: str) -> None:
    if _binding_health_total is not None:
        try:
            _binding_health_total.labels(outcome=outcome).inc()
        except Exception:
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
    return _int_env(_DEGRADE_ENV, _DEGRADE_DEFAULT, 1, 100)


def sweep_alert_window() -> int:
    cfg = _int_env(_SWEEP_ALERT_WINDOW_ENV, 300, 60, 3600)
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    return max(cfg, interval)


def sweep_alert_ttl() -> int:
    return _silence_seconds()


def sweep_max_keys() -> int:
    return _int_env(_SWEEP_MAX_KEYS_ENV, 512, 32, 8192)


def _silence_seconds() -> int:
    return max(_SWEEP_SILENCE_SECONDS, sweep_alert_window())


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
        from src.domains.mgmt.pipeline_config import get_scene_engine_binding
        binding = get_scene_engine_binding(scene_id, agent_type, repo_key=repo_key,
                                           user_id=user_id) or {}
    except Exception as e:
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
    except Exception as e:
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


def _key_str(key: tuple) -> str:
    return _STATE_KEY_SEP.join(str(x) for x in key)


def _parse_key(txt: str) -> tuple | None:
    parts = str(txt).split(_STATE_KEY_SEP)
    if len(parts) != 3:
        return None
    return (parts[0], parts[1], parts[2])


def _decode_state(payload: dict) -> tuple[dict, dict]:
    state: dict = {}
    evicted: dict = {}
    if not isinstance(payload, dict):
        return state, evicted
    for txt, val in (payload.get("state") or {}).items():
        key = _parse_key(txt)
        if key is not None and isinstance(val, dict):
            state[key] = val
    for txt, val in (payload.get("evicted") or {}).items():
        key = _parse_key(txt)
        if key is None:
            continue
        if isinstance(val, dict):
            evicted[key] = val
        else:
            try:
                evicted[key] = {"phase": UNBOUND, "first_seen": 0.0,
                                "last_emit": float(val)}
            except (TypeError, ValueError):
                continue
    return state, evicted


def _encode_state(state: dict, evicted: dict) -> dict:
    return {"state": {_key_str(k): v for k, v in state.items()},
            "evicted": {_key_str(k): v for k, v in evicted.items()}}


def _shadow(entry: dict) -> dict:
    return {"phase": str(entry.get("phase") or UNBOUND),
            "first_seen": float(entry.get("first_seen") or 0),
            "last_emit": float(entry.get("last_emit") or 0)}


def _prune_sweep_state(state: dict, evicted: dict, now: float) -> None:
    ttl = sweep_alert_ttl()
    stale = [k for k, v in state.items()
             if now - float(v.get("last_emit") or 0) > ttl]
    for k in stale:
        evicted[k] = _shadow(state.pop(k))
    expired = [k for k, v in evicted.items()
               if now - float(v.get("last_emit") or 0) > _SWEEP_SILENCE_SECONDS]
    for k in expired:
        evicted.pop(k, None)
    if len(state) > sweep_max_keys():
        overflow = sorted(state.items(),
                          key=lambda kv: float(kv[1].get("last_emit") or 0))
        for k, _v in overflow[:len(overflow) // 2]:
            evicted[k] = _shadow(state.pop(k))
    if len(evicted) > sweep_max_keys():
        stale_ev = sorted(evicted.items(),
                          key=lambda kv: float(kv[1].get("last_emit") or 0))
        for k, _v in stale_ev[:len(stale_ev) // 2]:
            evicted.pop(k, None)


@contextlib.contextmanager
def _replica_guard():
    if getattr(_sweep_tls, "depth", 0):
        _sweep_tls.depth += 1
        try:
            yield True
        finally:
            _sweep_tls.depth -= 1
        return
    from src.domains.runtime.engine import cleanup as _cleanup
    _lock = _cleanup.replica_lock("grape:sweeper:binding-health")
    try:
        held = bool(_lock.acquire())
    except Exception as _le:
        log.debug(f"binding_health replica lock unavailable: {_le}")
        held = True
    _sweep_tls.depth = 1 if held else 0
    try:
        yield held
    finally:
        _sweep_tls.depth = 0
        try:
            _lock.release()
        except Exception as _re:
            log.debug(f"binding_health replica lock release failed: {_re}")


def _load_state() -> tuple[dict, dict]:
    try:
        from src.domains.runtime import public as _rt
        raw = _rt.get_meta_value_any(_SHARED_STATE_META_KEY)
        payload = json.loads(raw) if raw else {}
        return _decode_state(payload)
    except Exception as e:
        log.debug(f"binding_health shared state load failed: {e}")
        with _sweep_lock:
            return dict(_sweep_state), dict(_sweep_evicted)


def _mutate_state(mutator):
    out: dict = {}

    def _apply(state: dict, evicted: dict):
        out["result"] = mutator(state, evicted)
        return _encode_state(state, evicted)

    def _run(payload: dict):
        state, evicted = _decode_state(payload)
        return _apply(state, evicted)

    try:
        from src.domains.runtime import public as _rt
        _rt.mutate_meta_json_any(_SHARED_STATE_META_KEY, _run)
        return out.get("result")
    except Exception as e:
        log.debug(f"binding_health shared state mutate failed: {e}")
        with _sweep_lock:
            state, evicted = dict(_sweep_state), dict(_sweep_evicted)
            result = mutator(state, evicted)
            _sweep_state.clear()
            _sweep_state.update(state)
            _sweep_evicted.clear()
            _sweep_evicted.update(evicted)
            return result


def _apply_unbound(state: dict, evicted: dict, key: tuple, now: float,
                   data: dict, silence: int) -> dict:
    _prune_sweep_state(state, evicted, now)
    st = state.get(key)
    if st is not None:
        prior_phase = str(st.get("phase") or UNBOUND)
        prior_emit = float(st.get("last_emit") or 0)
        first_seen = float(st.get("first_seen") or now)
    elif key in evicted:
        shadow = evicted[key]
        prior_phase = str(shadow.get("phase") or UNBOUND)
        prior_emit = float(shadow.get("last_emit") or 0)
        first_seen = float(shadow.get("first_seen") or 0) or now
    else:
        prior_phase = ""
        prior_emit = 0.0
        first_seen = now
    if st is None:
        st = {"phase": UNBOUND, "first_seen": first_seen, "last_emit": 0.0,
              "count": 0, "suppressed": 0}
        state[key] = st
        evicted.pop(key, None)
    st["count"] = int(st.get("count") or 0) + 1
    st["phase"] = UNBOUND
    total = int(st["count"])
    if prior_phase != UNBOUND or now - prior_emit >= silence:
        emitted = True
        suppressed = 0
        kind = "new" if prior_phase == "" else (
            "reappear" if prior_phase == RECOVERED else "reemit")
        st["suppressed"] = 0
        st["last_emit"] = now
        metrics_binding_inc({"new": "unbound_new", "reappear": "unbound_reappear"}
                            .get(kind, "unbound_reemit"))
    else:
        emitted = False
        kind = "suppressed"
        st["suppressed"] = int(st.get("suppressed") or 0) + 1
        suppressed = int(st["suppressed"])
        st["last_emit"] = prior_emit or now
        metrics_binding_inc("unbound_stable")
    return {"emitted": emitted, "suppressed": suppressed, "total_count": total,
            "kind": kind}


def alert_binding_unbound(repo_key: str, scene_id: str, agent_type: str,
                          state: dict) -> dict:
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _replica_guard() as held:
        if not held:
            metrics_binding_inc("unbound_not_holder")
            log.warning(
                f"[binding_health] unbound alert deferred to lock holder (Issue #6683): "
                f"scene={scene_id} repo={repo_key} agent={agent_type} "
                f"declared={state.get('declared_count')} "
                f"resolved={state.get('resolved_count')}")
            return {"emitted": False, "suppressed": 0, "total_count": 0,
                    "kind": "not_holder"}
        result = _mutate_state(
            lambda st, ev: _apply_unbound(st, ev, key, now, state,
                                          _silence_seconds())) or {}
    if result.get("emitted"):
        log.warning(
            f"[binding_health] unbound + (Issue #5512): scene={scene_id} repo={repo_key} "
            f"agent={agent_type} declared={state.get('declared_count')} "
            f"resolved={state.get('resolved_count')} "
            f"uids={state.get('unresolved_uids')} ids={state.get('unresolved_ids')} "
            f"suppressed={result.get('suppressed')} total_count={result.get('total_count')}")
    return {"emitted": bool(result.get("emitted")),
            "suppressed": int(result.get("suppressed") or 0),
            "total_count": int(result.get("total_count") or 0),
            "kind": result.get("kind", "")}


def alert_binding_recovered(repo_key: str, scene_id: str, agent_type: str) -> dict:
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")

    def _apply(state: dict, evicted: dict) -> dict:
        _prune_sweep_state(state, evicted, now)
        st = state.get(key)
        if st is None and key in evicted:
            shadow = evicted.pop(key)
            st = {"phase": UNBOUND,
                  "first_seen": float(shadow.get("first_seen") or 0) or now,
                  "last_emit": float(shadow.get("last_emit") or 0),
                  "count": 0, "suppressed": 0}
            state[key] = st
        if st is None or str(st.get("phase")) != UNBOUND:
            return {"emitted": False}
        duration = now - float(st.get("first_seen") or now)
        st["phase"] = RECOVERED
        st["last_emit"] = now
        st["suppressed"] = 0
        metrics_binding_inc("unbound_recovered")
        return {"emitted": True, "duration": duration}

    with _replica_guard() as held:
        if not held:
            return {"emitted": False}
        result = _mutate_state(_apply) or {}
    if result.get("emitted"):
        log.warning(
            f"[binding_health] recovered - (Issue #5512): scene={scene_id} "
            f"repo={repo_key} agent={agent_type} "
            f"unbound_duration={float(result.get('duration') or 0):.0f}s")
    return {"emitted": bool(result.get("emitted"))}


def alert_pool_idle_no_claimer(pool_tag: str, repo_key: str, engine_count: int,
                               idle_count: int, attempt: int, track: str = "id") -> dict:
    """池内引擎空闲但无 claimer 认领的节流 WARNING/计数（Issue #7625 观测项）。"""
    now = time.time()
    key = ("pool_idle", track or "", pool_tag or "", repo_key or "")
    with _sweep_lock:
        _prune_sweep_state(_sweep_state, _sweep_evicted, now)
        st = _sweep_state.get(key)
        if st is None:
            st = {"window_start": now, "last_emit": 0.0, "count": 0,
                  "suppressed": 0, "last_emit_count": 0}
            _sweep_state[key] = st
        st["count"] = int(st.get("count") or 0) + 1
        total = int(st["count"])
        emitted = now - float(st.get("last_emit") or 0) >= sweep_alert_window()
        if emitted:
            suppressed = int(st.get("suppressed") or 0)
            window_count = total - int(st.get("last_emit_count") or 0)
            st["last_emit"] = now
            st["last_emit_count"] = total
            st["suppressed"] = 0
        else:
            st["suppressed"] = int(st.get("suppressed") or 0) + 1
            suppressed = st["suppressed"]
            window_count = total - int(st.get("last_emit_count") or 0)
    if emitted:
        metrics_binding_inc("pool_idle_no_claimer")
        log.warning(
            f"[unclaimed_grace] pool_idle_no_claimer (Issue #7625): track={track} "
            f"pool_tag={pool_tag or '-'} repo={repo_key or '-'} "
            f"pool_engines={engine_count} idle_engines={idle_count} attempt={attempt} "
            f"window_count={window_count} suppressed={suppressed} total_count={total}")
    return {"emitted": emitted, "window_count": window_count,
            "suppressed": suppressed, "total_count": total}


def sweep_scene_binding_health(force: bool = False) -> dict:
    global _sweep_last_at
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    now = time.time()
    if not force and (now - _sweep_last_at) < interval:
        return {"skipped": True, "unbound": 0, "scenes": 0}
    _sweep_last_at = now
    stats = {"skipped": False, "scenes": 0, "unbound": 0, "new": 0, "recovered": 0,
             "stable": 0, "alerts": 0, "suppressed": 0, "held": True, "error": ""}
    with _replica_guard() as held:
        stats["held"] = bool(held)
        if not held:
            stats["skipped"] = True
            return stats
        try:
            from src.domains.mgmt import public as _mgmt_public
            rows = _mgmt_public.list_active_scene_bindings()
        except Exception as e:
            stats["error"] = str(e)
            log.warning(f"binding_health sweep: load scenes failed: {e}")
            return stats
        return _sweep_round(rows, stats)


def _sweep_round(rows, stats: dict) -> dict:
    from src.domains.runtime.public import node_agent_role

    seen = set()
    unbound_now = set()
    unreachable = set()
    for _row in rows:
        try:
            _rid, repo_key, scene_id, nodes_json = _row
        except (TypeError, ValueError):
            continue
        try:
            nodes = json.loads(nodes_json or "[]")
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
            key = (repo_key or "", scene_id or "", str(tag))
            if key in seen:
                continue
            seen.add(key)
            stats["scenes"] += 1
            state = scene_binding_state(scene_id, str(tag), repo_key=repo_key or "")
            if state.get("error"):
                unreachable.add(key)
                continue
            if state.get("status") == UNBOUND:
                unbound_now.add(key)
                stats["unbound"] += 1
                res = alert_binding_unbound(repo_key or "", scene_id or "", str(tag), state)
                if res.get("emitted"):
                    stats["alerts"] += 1
                    if res.get("kind") == "new":
                        stats["new"] += 1
                else:
                    stats["stable"] += 1
                    stats["suppressed"] += 1
    prev_state, prev_evicted = _load_state()
    gone = [k for k, v in prev_state.items()
            if str(v.get("phase")) == UNBOUND and k not in unbound_now
            and k not in unreachable]
    gone.extend(k for k, v in prev_evicted.items()
                if str(v.get("phase") or UNBOUND) == UNBOUND
                and k not in unbound_now and k not in unreachable)
    for repo_key, scene_id, agent_type in gone:
        res = alert_binding_recovered(repo_key, scene_id, agent_type)
        if res.get("emitted"):
            stats["recovered"] += 1
    if stats["unbound"] or stats["recovered"]:
        samples = "; ".join(
            f"scene={k[1]} repo={k[0]} agent={k[2]}"
            for k in list(unbound_now)[:3]) or "n/a"
        log.warning(f"binding_health sweep: {stats['unbound']} unbound key(s) "
                    f"new={stats['new']} recovered={stats['recovered']} "
                    f"stable={stats['stable']} emitted={stats['alerts']} "
                    f"suppressed={stats['suppressed']} (Issue #5512) "
                    f"samples=[{samples}]")
    return stats
