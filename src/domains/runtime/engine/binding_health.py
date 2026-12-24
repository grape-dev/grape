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
# 窗口/容量为临时工程占位（非 measured），env 可覆盖；定案证据缺口见
# docs/issue-5469/pending-values.md。TTL 由静默期派生（见 sweep_alert_ttl），不再 env 化。
_SWEEP_ALERT_WINDOW_ENV = "BINDING_SWEEP_ALERT_WINDOW"
_SWEEP_MAX_KEYS_ENV = "BINDING_SWEEP_MAX_KEYS"
_SWEEP_INTERVAL_ENV = "BINDING_HEALTH_SWEEP_INTERVAL"

# 同键静默期：一次 emit 后 24h 内同键不再重发明细（Issue #6683 验收：
# 无变化时同一 (repo, scene, agent) 24h 内 emit ≤ 1 条）。
_SWEEP_SILENCE_SECONDS = 86400

# 抑制状态落 meta 共享存储：持锁副本轮换或进程重启后，新持有者读回同一
# last_emit/phase，不再按「首见」重发。键编码用不可见分隔符，避免三元组拼接歧义。
_SHARED_STATE_META_KEY = "binding_health_sweep_state"
_STATE_KEY_SEP = "\x1f"

# key -> {"phase": "unbound"|"recovered", "first_seen": float,
#         "last_emit": float, "count": int, "suppressed": int}
# 生产路径以 meta 为准；这两个进程内 dict 只在 meta 不可用时兜底。
_sweep_state: dict = {}
# 容量/TTL 淘汰后的影子记录：重建键仍落在静默期内则继续静默，
# 不得因淘汰按「首见」重发。影子保留 phase 与 first_seen，
# 使淘汰期间的恢复边沿与 unbound_duration 仍然可用。
_sweep_evicted: dict = {}
_sweep_lock = threading.Lock()
_sweep_last_at = 0.0
_sweep_tls = threading.local()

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
        "unbound/fast_fail/unbound_new/unbound_reemit/unbound_stable/"
        "unbound_reappear/unbound_recovered/unbound_not_holder",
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


# 同键最短重述间隔下限：配置值与巡检间隔取大者，作为 24h 静默之外的额外下限。
# 数值定案仍缺测量证据，见 docs/issue-5469/pending-values.md。
def sweep_alert_window() -> int:
    cfg = _int_env(_SWEEP_ALERT_WINDOW_ENV, 300, 60, 3600)
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    return max(cfg, interval)


# TTL = 淘汰前同键静默驻留时长。它只承担静默状态驻留：静默未满即淘汰会让键
# 按「首见」重发，超过静默期则无额外抑制收益（活跃/影子条目数已由
# sweep_max_keys() 另行封顶）。故取值锚定静默期本身，来源为 Issue #6683 验收
# 口径「同键 24h emit ≤ 1」（docs/issue-6683/spec.md），不再保留无出处的 604800 上界。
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
        else:  # 兼容旧影子形态（仅 last_emit 浮点）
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
    # 影子记录只在静默期内有意义；超期即可彻底遗忘。
    expired = [k for k, v in evicted.items()
               if now - float(v.get("last_emit") or 0) > _SWEEP_SILENCE_SECONDS]
    for k in expired:
        evicted.pop(k, None)
    # 容量超限：淘汰最旧的一半，活性态降级为影子记录（静默期判定不失效）。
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
    """跨副本命名锁：同一线程嵌套调用复用外层持有，未持锁时调用方应跳过 emit。

    SWEEPER_LOCK_MODE=own 且 runtime 有独立 DSN 时才真正互斥；legacy 下
    `_ReplicaLock.acquire()` 恒 True，跨副本单发退化为「每副本各发」。
    """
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
    except Exception as _le:  # noqa: BLE001 - 锁不可用按既有 fail-open
        log.debug(f"binding_health replica lock unavailable: {_le}")
        held = True
    _sweep_tls.depth = 1 if held else 0
    try:
        yield held
    finally:
        _sweep_tls.depth = 0
        try:
            _lock.release()
        except Exception as _re:  # noqa: BLE001
            log.debug(f"binding_health replica lock release failed: {_re}")


def _load_state() -> tuple[dict, dict]:
    try:
        from src.domains.runtime import public as _rt
        raw = _rt.get_meta_value_any(_SHARED_STATE_META_KEY)
        payload = json.loads(raw) if raw else {}
        return _decode_state(payload)
    except Exception as e:  # noqa: BLE001 - 共享存储不可用回落进程内快照
        log.debug(f"binding_health shared state load failed: {e}")
        with _sweep_lock:
            return dict(_sweep_state), dict(_sweep_evicted)


def _mutate_state(mutator):
    """在共享状态上执行 mutator(state, evicted)，原子落库；返回 mutator 结果。"""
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
    except Exception as e:  # noqa: BLE001 - 共享存储不可用回落进程内状态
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
        # 继承先前的 emit 时间：否则下一轮 _prune_sweep_state 会把刚重建的状态判 stale，
        # 影子被清零后回落「首见」重发（Issue #6683 淘汰路径 24h 静默失效）。
        st["last_emit"] = prior_emit or now
        metrics_binding_inc("unbound_stable")
    return {"emitted": emitted, "suppressed": suppressed, "total_count": total,
            "kind": kind}


def alert_binding_unbound(repo_key: str, scene_id: str, agent_type: str,
                          state: dict) -> dict:
    """边沿触发：首见 / 恢复后再现 / 静默期满才 emit 明细，其余仅累计 suppressed。"""
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _replica_guard() as held:
        if not held:
            # 其它副本持有巡检锁：由该副本的巡检轮负责本轮 emit，避免跨副本重复。
            # 快速失败调用点不消费返回值，非持锁分支必须自行留痕并计数，
            # 否则该键不在巡检 rows 时告警静默消失（Issue #6683 QA CS3-01）。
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
    """unbound → bound 边沿：输出一行 `-` diff，之后同键再现按恢复后再现 emit。"""
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")

    def _apply(state: dict, evicted: dict) -> dict:
        _prune_sweep_state(state, evicted, now)
        st = state.get(key)
        if st is None and key in evicted:
            # 淘汰期间发生的恢复也要补出 `-` 行：影子保留 phase/first_seen。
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


def sweep_scene_binding_health(force: bool = False) -> dict:
    global _sweep_last_at
    interval = _int_env(_SWEEP_INTERVAL_ENV, 600, 30, 86400)
    now = time.time()
    if not force and (now - _sweep_last_at) < interval:
        return {"skipped": True, "unbound": 0, "scenes": 0}
    _sweep_last_at = now
    stats = {"skipped": False, "scenes": 0, "unbound": 0, "new": 0, "recovered": 0,
             "stable": 0, "alerts": 0, "suppressed": 0, "held": True, "error": ""}
    # 跨副本单发（Issue #6683）：仅持锁副本产出明细与汇总行；未持锁副本静默且
    # 不递增计数。锁基础设施异常按 _ReplicaLock 既有语义 fail-open 放行。
    with _replica_guard() as held:
        stats["held"] = bool(held)
        if not held:
            stats["skipped"] = True
            return stats
        # 先抢锁再读库：未持锁副本不再每轮做一次 DB 读（Issue #6683 F7）。
        try:
            from src.domains.mgmt import public as _mgmt_public
            rows = _mgmt_public.list_active_scene_bindings()
        except Exception as e:  # noqa: BLE001 - 巡检失败不阻断 reap 主链路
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
            # 键序与 alert_binding_unbound 一致（repo, scene, agent），恢复边沿按同一键比对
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
    # 恢复边沿：上一轮 unbound、本轮不再 unbound（绑定恢复或键消失）的键输出 `-` diff。
    # 关键：判据是「本轮是否仍 unbound」而非「键是否还在 rows」——节点恢复绑定后
    # 仍留在 rows，用 seen 判会永远漏掉最常见的恢复形态。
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
