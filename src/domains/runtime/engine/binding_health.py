"""Issue #5512：场景引擎绑定健康（unbound 显式化 / 快速失败 / 巡检告警）。

背景：场景节点绑定的 ``engine_runtime_uid`` 全部解析不到在线实例时，旧链路
``GET /scenes/{id}/engine-status`` 返回 ``engines=[]`` 却 ``all_offline=false``
（三态矛盾），PR 订阅任务空等 900s 硬窗口后仍按 ``unclaimed`` 判死。本模块把
「绑定声明 → 实例解析」的结果收敛成显式三态，供读路径（engine-status）、派发
前置校验与周期巡检共用同一把尺子：

- ``no_binding``：节点未配置绑定（保持全量广播，非异常）；
- ``bound``：声明的 uid/id 全部解析到实例；
- ``partial``：部分声明解析不到（仍可能有在线实例，按 online 继续）；
- ``unbound``：声明了绑定但一个都解析不到（必须显式暴露 + 快速失败）。

本模块只做判定与留痕，不写任务状态、不派发；调用方据 ``status`` 走各自收敛
分支（service._check_stale_queued_tasks 的 ``[unbound]`` 快速失败、scenes.py 的
``unbound_nodes`` 聚合等）。
"""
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

# 连续 N 次 unclaimed 后自动降级的阈值（Spec 默认 3）。
_DEGRADE_DEFAULT = 3
_DEGRADE_ENV = "BINDING_UNCLAIMED_DEGRADE_THRESHOLD"

# 周期巡检收敛窗口（同 scene+agent 的 unbound 告警窗口内只完整输出一次）。
# 三个数值均为临时工程占位（非 measured），env 可覆盖；定案证据缺口见
# docs/issue-5469/pending-values.md。
_SWEEP_ALERT_WINDOW_ENV = "BINDING_SWEEP_ALERT_WINDOW"
_SWEEP_ALERT_TTL_ENV = "BINDING_SWEEP_ALERT_TTL"
_SWEEP_MAX_KEYS_ENV = "BINDING_SWEEP_MAX_KEYS"
_sweep_state: dict = {}
_sweep_lock = threading.Lock()
_sweep_last_at = 0.0

# A13 观测接入（架构守护终审 2026-12-08）：绑定健康 unbound/degraded/fast-fail 三计数。
# 注册失败降级 None 不阻断判定路径；重导入经 registry 锚点复用同一实例（模式对齐
# a2a_sha_authority.py / stale_uid.py 的 _obs_counter，避免 DuplicateTimeseries）。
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
        "scene binding health outcomes (issue #5512): unbound/degraded/fast_fail",
        ["outcome"])
except Exception as _e:  # noqa: BLE001
    _binding_health_total = None
    log.warning(f"binding health counter unavailable: {type(_e).__name__}: {_e}")


def metrics_binding_inc(outcome: str) -> None:
    """埋点失败不改变绑定判定（Metrics 不可用 = 降级观测）。"""
    if _binding_health_total is not None:
        try:
            _binding_health_total.labels(outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            pass


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    """健壮解析整数型 env：缺省/非法/越界回落默认值，绝不在导入期抛异常。"""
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
    """绑定全失效时的快速失败窗口（秒），默认 120、限制 60..900。"""
    return _int_env(_FAST_FAIL_ENV, _FAST_FAIL_DEFAULT, _FAST_FAIL_MIN, _FAST_FAIL_MAX)


def degrade_threshold() -> int:
    """同场景连续 unclaimed 自动降级阈值（次），默认 3、限制 1..100。"""
    return _int_env(_DEGRADE_ENV, _DEGRADE_DEFAULT, 1, 100)


# <undecided: 需要巡检告警频次、(repo, scene, agent) 组合规模分布与告警
# 重复率测量定案；当前默认值均为临时工程占位，见
# docs/issue-5469/pending-values.md>
def sweep_alert_window() -> int:
    """unbound 告警收敛窗口（秒），默认 300、限制 60..3600。"""
    return _int_env(_SWEEP_ALERT_WINDOW_ENV, 300, 60, 3600)


def sweep_alert_ttl() -> int:
    """巡检状态留存 TTL（秒），默认 3600、限制 600..86400。"""
    return _int_env(_SWEEP_ALERT_TTL_ENV, 3600, 600, 86400)


def sweep_max_keys() -> int:
    """巡检状态字典键上限，默认 512、限制 32..8192。"""
    return _int_env(_SWEEP_MAX_KEYS_ENV, 512, 32, 8192)


def classify_binding(declared_count: int, resolved_count: int) -> str:
    """声明数 vs 解析数 → 显式三态（供 engine-status / 派发 / 巡检共用）。

    - declared_count <= 0 → no_binding（未配置，广播语义）
    - resolved_count <= 0 → unbound（声明了但一个都解析不到）
    - resolved_count < declared_count → partial（部分悬空，仍有可用实例）
    - 其余 → bound
    """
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
    """读取场景节点绑定并解析实例，返回显式状态（不写库、不派发）。

    uid 优先回落 id（与 get_scene_engine_binding 同源），解析异常按 ``error``
    返回、``status`` 保持空串（调用方不得据此判死，避免一次 DB 抖动误杀）。
    """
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
    """unbound 状态的统一失败文案（原因码 ``[unbound]``，与 offline/unclaimed 可区分）。"""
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
    stale = [k for k, v in _sweep_state.items()
             if now - float(v.get("last_emit") or 0) > sweep_alert_ttl()]
    for k in stale:
        _sweep_state.pop(k, None)
    if len(_sweep_state) <= sweep_max_keys():
        return
    overflow = sorted(_sweep_state.items(), key=lambda kv: float(kv[1].get("last_emit") or 0))
    for k, _v in overflow[:len(overflow) // 2]:
        _sweep_state.pop(k, None)


def alert_binding_unbound(repo_key: str, scene_id: str, agent_type: str,
                          state: dict) -> dict:
    """unbound 结构化告警，按 (repo, scene, agent) 窗口收敛（与 scene_missing 同款）。"""
    now = time.time()
    key = (repo_key or "", scene_id or "", agent_type or "")
    with _sweep_lock:
        _prune_sweep_state(now)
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
        log.warning(
            f"[binding_health] unbound (Issue #5512): scene={scene_id} repo={repo_key} "
            f"agent={agent_type} declared={state.get('declared_count')} "
            f"resolved={state.get('resolved_count')} "
            f"uids={state.get('unresolved_uids')} ids={state.get('unresolved_ids')} "
            f"window_count={window_count} suppressed={suppressed} total_count={total}")
    return {"emitted": emitted, "window_count": window_count,
            "suppressed": suppressed, "total_count": total}


def sweep_scene_binding_health(force: bool = False) -> dict:
    """周期巡检：扫描所有启用场景的节点绑定，unbound 即产出可观测告警。

    由 ``reap_stale_runtimes`` 每轮调用，内部按 ``BINDING_HEALTH_SWEEP_INTERVAL``
    （默认 600s）节流；``force=True`` 供测试/运维手动触发。只读 + 告警，不改绑定
    （真实清理仍由 ``_detach_dead_engine_bindings`` 负责）。
    """
    global _sweep_last_at
    interval = _int_env("BINDING_HEALTH_SWEEP_INTERVAL", 600, 30, 86400)
    now = time.time()
    if not force and (now - _sweep_last_at) < interval:
        return {"skipped": True, "unbound": 0, "scenes": 0}
    _sweep_last_at = now
    import json as _json
    stats = {"skipped": False, "scenes": 0, "unbound": 0, "alerts": 0, "error": ""}
    from src.domains.runtime.public import node_agent_role
    try:
        # 复用 mgmt.public 的活跃场景绑定读原语，不另造同名副本。
        from src.domains.mgmt import public as _mgmt_public
        rows = _mgmt_public.list_active_scene_bindings()
    except Exception as e:  # noqa: BLE001 - 巡检失败不阻断 reap 主链路
        stats["error"] = str(e)
        log.warning(f"binding_health sweep: load scenes failed: {e}")
        return stats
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
            key = (scene_id or "", repo_key or "", str(tag))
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
    if stats["unbound"]:
        log.warning(f"binding_health sweep: {stats['unbound']} unbound scene node(s), "
                    f"{stats['alerts']} alert(s) emitted (Issue #5512)")
    return stats