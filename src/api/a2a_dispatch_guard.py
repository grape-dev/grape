from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.a2a_context import a2a_context_key

A2A_IDEMPOTENCY_WINDOW_SECONDS = int(os.getenv("A2A_IDEMPOTENCY_WINDOW_SECONDS", "120"))
A2A_DISPATCH_STORM_WINDOW_SECONDS = int(os.getenv("A2A_DISPATCH_STORM_WINDOW_SECONDS", "600"))
A2A_DISPATCH_STORM_THRESHOLD = int(os.getenv("A2A_DISPATCH_STORM_THRESHOLD", "2"))

ISSUE_NODE_INFLIGHT_REASON = "issue_node_inflight_mutex"
_ISSUE_NODE_AGENT = "issue"

CODING_NODE_INFLIGHT_REASON = "coding_node_inflight_mutex"
_CODING_AGENT = "coding"

_ACTIVE_STATUS = ("running", "dispatched")
_WINDOW_DEDUP_STATUS = ()


def _parse_ts(value):
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        raw = value.isoformat()
    else:
        raw = str(value or "").strip()
    if not raw:
        return None
    from src.kernel.time_utils import normalize_event_time
    try:
        dt = datetime.fromisoformat(str(normalize_event_time(raw)).replace("Z", "+00:00"))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _utc_now():
    return datetime.now(timezone.utc)


def _is_excluded(seq, exclude_seq: int) -> bool:
    if not exclude_seq:
        return False
    try:
        return int(seq or 0) == int(exclude_seq)
    except (TypeError, ValueError):
        return False


def resolve_scene(repo_key: str, issue_number) -> tuple:
    scene_id = "default"
    try:
        from src.api.session_store import get_issue_scene
        _sid, _ = get_issue_scene(repo_key, f"#{issue_number}")
        scene_id = _sid or "default"
    except Exception as _e:
        log.warning(f"A2A guard: resolve issue scene failed: {_e}")
    nodes = []
    try:
        from src.domains.mgmt.pipeline_config import get_pipeline_config
        _cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        nodes = _cfg.get("nodes") or []
    except Exception as _e:
        log.warning(f"A2A guard: resolve pipeline nodes failed: {_e}")
    return scene_id, nodes


def pipeline_order(nodes: list) -> list:
    ids = [str(n.get("id") or "").strip() for n in nodes if str(n.get("id") or "").strip()]
    if not ids:
        return []
    nxt = {str(n.get("id") or "").strip(): str(n.get("next") or "").strip()
           for n in nodes if str(n.get("id") or "").strip()}
    targets = set(nxt.values())
    heads = [i for i in ids if i not in targets]
    if heads:
        order, seen = [], set()
        cur = heads[0]
        while cur and cur in nxt and cur not in seen:
            seen.add(cur)
            order.append(cur)
            cur = nxt.get(cur, "")
        if len(order) == len(ids):
            return order
    return ids


def _normalize_scene(scene_id: str) -> str:
    return str(scene_id or "").strip()


def _query_active_events(repo_key: str, issue_id: str,
                         statuses=_ACTIVE_STATUS):
    _statuses = tuple(statuses or _ACTIVE_STATUS)
    try:
        from src.domains.runtime import public as _runtime_public
        return _runtime_public.a2a_active_event_rows(repo_key, issue_id, _statuses)
    except Exception as _e:
        log.warning(f"A2A guard: active event query failed: {_e}")
        return []


def _collect_downstream(repo_key: str, issue_number, target_agent: str,
                        scene_id: str, order: list, target_idx: int,
                        exclude_seq: int, statuses) -> list:
    _downstream = []
    for seq, agent, status, created_at, row_scene in _query_active_events(
            repo_key, f"#{issue_number}", statuses):
        if _is_excluded(seq, exclude_seq):
            continue
        agent = str(agent or "").strip()
        if agent == target_agent or agent not in order:
            continue
        _row_scene = _normalize_scene(row_scene)
        if _row_scene and scene_id and _row_scene != scene_id:
            continue
        if order.index(agent) > target_idx:
            _downstream.append({"seq": seq, "agent": agent, "status": status,
                                "created_at": created_at})
    return _downstream


def find_running_downstream(repo_key: str, issue_number, target_agent: str,
                            scene_id: str, nodes: list,
                            exclude_seq: int = 0) -> dict:
    order = pipeline_order(nodes)
    if not order:
        log.warning(
            "A2A guard: pipeline nodes empty — downstream-running gate disabled "
            "repo=%s issue=#%s target=%s (scene config missing?)",
            repo_key, issue_number, target_agent)
        return {}
    if target_agent not in order:
        return {}
    target_idx = order.index(target_agent)
    scene_id = _normalize_scene(scene_id)
    try:
        _exclude_seq = int(exclude_seq or 0)
    except Exception as _ee:
        log.warning(
            "A2A guard: invalid exclude_seq=%r, fallback to 0 "
            "(self event may self-block) repo=%s issue=#%s target=%s: %s",
            exclude_seq, repo_key, issue_number, target_agent, _ee)
        _exclude_seq = 0
    _blocking = _collect_downstream(
        repo_key, issue_number, target_agent, scene_id, order, target_idx,
        _exclude_seq, _ACTIVE_STATUS)
    if not _blocking:
        return {}
    _queued_blocking = _collect_downstream(
        repo_key, issue_number, target_agent, scene_id, order, target_idx,
        _exclude_seq, ("queued",))
    _blocking_seqs = sorted({int(_b["seq"] or 0)
                             for _b in _blocking + _queued_blocking} - {0})
    return dict(_blocking[0], blocking_seqs=_blocking_seqs)


def find_window_duplicate(repo_key: str, issue_number, target_agent: str,
                          scene_id: str, window_seconds: int | None = None,
                          exclude_seq: int = 0,
                          idempotency_key: str = "") -> dict:
    window = A2A_IDEMPOTENCY_WINDOW_SECONDS if window_seconds is None else window_seconds
    if window <= 0:
        return {}
    cutoff = _utc_now() - timedelta(seconds=window)
    scene_id = _normalize_scene(scene_id)
    from src.domains.runtime.engine.qa_verdict_dispatch_guard import (
        event_round, extract_round_from_text,
    )
    cur_round = extract_round_from_text(str(idempotency_key or ""))
    try:
        from src.domains.runtime import public as _runtime_public
        rows = _runtime_public.a2a_window_dedup_rows(
            repo_key, f"#{issue_number}", target_agent)
    except Exception as _e:
        log.warning(f"A2A guard: window duplicate query failed: {_e}")
        return {}
    for row in rows:
        seq, created_at, status, row_scene = row[0], row[1], row[2], row[3]
        row_idem = str(row[4] or "") if len(row) > 4 else ""
        row_payload = row[5] if len(row) > 5 else None
        row_result = row[6] if len(row) > 6 else ""
        row_summary = row[7] if len(row) > 7 else ""
        if _is_excluded(seq, exclude_seq):
            continue
        if str(status or "").strip() not in _WINDOW_DEDUP_STATUS:
            continue
        _row_scene = _normalize_scene(row_scene)
        if _row_scene and scene_id and _row_scene != scene_id:
            continue
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        if cur_round:
            try:
                _payload = json.loads(row_payload or "{}")
            except Exception:
                _payload = {}
            cand_round = event_round(
                _payload if isinstance(_payload, dict) else {}, row_idem,
                row_result or "", row_summary or "")
            if cand_round and cand_round != cur_round:
                continue
        return {"seq": seq, "created_at": created_at, "status": status}
    return {}


def claim_issue_dispatch_lease(repo_key: str, issue_number,
                               target_agent: str = "coding",
                               current_seq: int = 0) -> dict:
    try:
        cur = int(current_seq or 0)
    except (TypeError, ValueError):
        cur = 0
    if not repo_key or not target_agent:
        return {}
    _issue_ref = f"#{issue_number}" if issue_number else "#0"
    try:
        from src.domains.runtime.event_store import claim_stage_guard, update_event_guard_seq
        ok, holder = claim_stage_guard(
            repo_key, _issue_ref, target_agent, allow_seq=cur)
        if not ok:
            return holder or {}
        if cur > 0:
            update_event_guard_seq(repo_key, _issue_ref, target_agent, cur)
        return {}
    except Exception as _e:
        log.warning(f"A2A guard: claim issue dispatch lease failed "
                    f"repo={repo_key} issue=#{issue_number} agent={target_agent}: {_e}")
        return {}


def find_active_duplicate(repo_key: str, issue_number, target_agent: str,
                          scene_id: str, context_key: str = "",
                          window_seconds: int | None = None,
                          include_same_context: bool = False,
                          exclude_seq: int = 0,
                          exclude_seqs: set | None = None) -> dict:
    if not include_same_context and not context_key:
        return {}
    window = A2A_IDEMPOTENCY_WINDOW_SECONDS if window_seconds is None else window_seconds
    if window <= 0:
        return {}
    cutoff = _utc_now() - timedelta(seconds=window)
    scene_id = _normalize_scene(scene_id)
    try:
        from src.domains.runtime import public as _runtime_public
        rows = _runtime_public.a2a_active_dup_rows(
            repo_key, f"#{issue_number}", target_agent, _ACTIVE_STATUS)
    except Exception as _e:
        log.warning(f"A2A guard: active duplicate query failed: {_e}")
        return {}
    for seq, created_at, status, row_scene, payload_raw in rows:
        if _is_excluded(seq, exclude_seq):
            continue
        if exclude_seqs and int(seq) in exclude_seqs:
            continue
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        _row_scene = _normalize_scene(row_scene)
        if _row_scene and scene_id and _row_scene != scene_id:
            continue
        _row_idem, _row_ctx = "", ""
        try:
            _p = json.loads(payload_raw or "{}")
            if isinstance(_p, dict):
                _row_idem = str(_p.get("idempotency_key") or "")
                _row_ctx = str(_p.get("context") or "")
        except Exception:
            pass
        _row_key = a2a_context_key(_row_idem, _row_ctx)
        if not include_same_context and (not _row_key or _row_key == context_key):
            continue
        return {"seq": seq, "agent": target_agent, "status": status,
                "created_at": created_at}
    return {}


def window_key(issue_number, scene_id: str, target_agent: str,
               window_seconds: int | None = None) -> str:
    window = A2A_IDEMPOTENCY_WINDOW_SECONDS if window_seconds is None else window_seconds
    bucket = int(_utc_now().timestamp() // max(window, 1))
    raw = f"{str(issue_number).lstrip('#')}|{scene_id or ''}|{target_agent}|{window}|{bucket}"
    return "a2a:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def detect_dispatch_storm(repo_key: str, issue_number, target_agent: str,
                          upcoming: int = 1, window_seconds: int | None = None) -> dict:
    window = A2A_DISPATCH_STORM_WINDOW_SECONDS if window_seconds is None else window_seconds
    cutoff = _utc_now() - timedelta(seconds=max(window, 1))
    count = 0
    try:
        from src.domains.runtime import public as _runtime_public
        rows = _runtime_public.a2a_storm_event_times(
            repo_key, f"#{issue_number}", target_agent)
        skip_rows = _runtime_public.a2a_storm_skip_rows(
            repo_key, f"#{issue_number}")
    except Exception as _e:
        log.warning(f"A2A guard: storm detection query failed: {_e}")
        rows, skip_rows = [], []
    for (created_at,) in rows:
        dt = _parse_ts(created_at)
        if dt is not None and dt >= cutoff:
            count += 1
    _marker = f"target={target_agent} "
    for created_at, detail in skip_rows:
        _detail = str(detail or "")
        if _detail != f"target={target_agent}" and not _detail.startswith(_marker):
            continue
        dt = _parse_ts(created_at)
        if dt is not None and dt >= cutoff:
            count += 1
    count += max(int(upcoming or 0), 0)
    alerted = count >= A2A_DISPATCH_STORM_THRESHOLD
    if alerted:
        log.warning(
            "A2A_DISPATCH_ALERT: repeated a2a_event dispatch within %ss "
            "repo=%s issue=#%s agent=%s count=%s threshold=%s (编排抖动排查)",
            window, repo_key, issue_number, target_agent, count,
            A2A_DISPATCH_STORM_THRESHOLD)
    return {"count": count, "alerted": alerted, "window": window}


def _find_inflight_coding_node(repo_key: str, issue_number, exclude_seq: int = 0) -> dict:
    try:
        from src.domains.runtime.event_store import find_inflight_issue_node
        return find_inflight_issue_node(
            repo_key, f"#{issue_number}", exclude_seq=exclude_seq,
            agent_type=_CODING_AGENT) or {}
    except Exception as e:
        log.warning(f"A2A guard: coding in-flight query failed: {e}")
        return {}


def _coding_branch_hint(issue_number, pr_number) -> str:
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.domains.runtime.engine.repogit import _issue_branch
        num = native_issue_number(issue_number)
        if not num:
            return ""
        return _issue_branch(num, pr_number)
    except Exception:
        return ""


def _inflight_coding_hint(issue_number, inflight: dict) -> dict:
    seq = int((inflight or {}).get("seq") or 0)
    task_id = ""
    if seq > 0:
        try:
            from src.domains.runtime import public as runtime_public
            task_id = str(runtime_public.latest_task_id_for_event(seq) or "")
        except Exception as e:
            log.debug(f"A2A guard: inflight coding task lookup failed seq={seq}: {e}")
    return {"inflight_seq": seq,
            "inflight_task_id": task_id,
            "inflight_branch": _coding_branch_hint(
                issue_number, (inflight or {}).get("pr_number") or "")}


def _inflight_coding_holder(repo_key: str, issue_number: str,
                            inflight: dict) -> dict | None:
    if not inflight:
        return None
    from src.domains.runtime.event_store import make_stage_guard_holder
    holder = make_stage_guard_holder(
        repo_key, f"#{issue_number}", _CODING_AGENT,
        seq=inflight.get("seq") or 0,
        created_at=inflight.get("created_at", ""),
        event_type=inflight.get("event_type", ""),
        status=inflight.get("status", ""))
    holder.update(_inflight_coding_hint(issue_number, inflight))
    holder["mutex_reason"] = CODING_NODE_INFLIGHT_REASON
    return holder


def append_guarded_a2a_event(repo_key: str, issue_number, target_agent: str,
                             scene_id: str, *, title: str, summary: str,
                             payload: dict, actor: str = "", status: str = "running",
                             context_key: str = "", idempotency_key: str = "",
                             fingerprint: str = "",
                             dispatch_key: str = "",
                             window_seconds: int | None = None,
                             exclude_seq: int = 0, entity_type: str = "",
                             skill: str = "",
                             allow_round_supersede: bool = True):
    """原子「门禁复查 + 事件落库」（Issue #1770 审查 P4）。

    在同一 ``db_lock``（RLock）内先复查时间窗/活跃重复，再调用 ``append_event``
    落库，消除「门禁查询」与「事件插入」分属不同锁段导致的并发同键双落库。
    ``exclude_seq`` 透传到三次复查，确保手动补发（a2a-redo）在原子阶段仍能
    排除源事件自身（Issue #1962）。
    返回 ``(kind, value)``：

    - ``("ok", seq)``：已落库；
    - ``("duplicate_key", {...})``：时间窗内已有 completed 或同上下文活跃事件；
    - ``("active_dispatch", {...})``：短窗内已有不同上下文的活跃事件；
    - ``("duplicate_fingerprint", {...})``：Issue #4909 同 payload fingerprint
      在窗口内已派发（含并发同键只有一路落库）；
    - ``("cross_channel_active", {...})``：Issue #5119 同 Issue 同阶段已有
      issue_updated/a2a 在跑事件持有阶段守卫，复用已有执行、不新建事件。
      Issue #6892：目标为 issue 节点且同单任意场景存在在途 issue 节点时同样命中
      该 kind（holding 由 ``event_skipped`` 的 ``issue_node_inflight_mutex`` 留痕）。
      Issue #7613：本单存在目标场景等于当前派发场景的 ``cross_scene_handoff``
      记录时，旧场景同阶段非终态事件先在同事务内收口为 ``superseded`` 再正常
      落库接管；只有非移交冲突才保持上述拒绝语义。

    Issue #4909：``fingerprint`` 非空时在落库前做台账原子占位
    （``UNIQUE(repo_key, fingerprint)``），成功后绑定本次事件 seq；落库失败释放
    占位，避免空占位在窗口内阻塞后续派发。
    """
    from src.kernel.session_manager import db, db_lock
    from src.domains.runtime.event_store import append_event
    with db_lock:
        from src.domains.runtime.event_store import prepare_a2a_round_dedup
        _round = prepare_a2a_round_dedup(
            repo_key, issue_number, target_agent, payload,
            exclude_seq=exclude_seq, allow_supersede=allow_round_supersede)
        if _round.get("reuse_seq"):
            from src.kernel.a2a_round_metrics import dedup_hit_inc
            dedup_hit_inc("handoff")
            return "duplicate_key", {
                "seq": int(_round["reuse_seq"]),
                "status": _round.get("reuse_status") or "",
                "reused": True,
                "dedup_reason": "same_round",
            }
        _supersede_seqs = [int(s) for s in (_round.get("supersede_seqs") or [])]
        if _supersede_seqs:
            _planned = set(_supersede_seqs)
            from src.domains.runtime.event_store import find_inflight_issue_node
            if str(target_agent or "").strip().lower() == _ISSUE_NODE_AGENT:
                from src.domains.runtime.event_store import make_stage_guard_holder
                _inflight_issue = find_inflight_issue_node(
                    repo_key, f"#{issue_number}", exclude_seq=exclude_seq,
                    exclude_seqs=_planned) or {}
                if _inflight_issue:
                    _holder = make_stage_guard_holder(
                        repo_key, f"#{issue_number}", _ISSUE_NODE_AGENT,
                        seq=_inflight_issue.get("seq") or 0,
                        created_at=_inflight_issue.get("created_at", ""),
                        event_type=_inflight_issue.get("event_type", ""),
                        status=_inflight_issue.get("status", ""))
                    if str(_inflight_issue.get("event_type") or "") != "issue_updated":
                        _holder["mutex_reason"] = ISSUE_NODE_INFLIGHT_REASON
                    record_skip(
                        repo_key, issue_number, _ISSUE_NODE_AGENT,
                        ISSUE_NODE_INFLIGHT_REASON,
                        detail=(f"target={target_agent} "
                                f"held_by_seq={_holder['seq']} "
                                f"status={_holder['status']} "
                                f"event_type={_holder['event_type']} "
                                f"scene={_inflight_issue.get('scene_id', '')}"))
                    return "cross_channel_active", _holder
            _active = find_active_duplicate(
                repo_key, issue_number, target_agent, scene_id, context_key,
                window_seconds, exclude_seq=exclude_seq, exclude_seqs=_planned)
            if _active:
                return "active_dispatch", _active
        if not _supersede_seqs:
            _dup = find_window_duplicate(
                repo_key, issue_number, target_agent, scene_id, window_seconds,
                exclude_seq=exclude_seq, idempotency_key=idempotency_key)
            if _dup:
                return "duplicate_key", _dup
            _active = find_active_duplicate(
                repo_key, issue_number, target_agent, scene_id, context_key,
                window_seconds, exclude_seq=exclude_seq)
            if _active:
                return "active_dispatch", _active
            # 并发复查：同上下文活跃事件已存在 → 按重复处理，禁止第二次落库。
            _same = find_active_duplicate(
                repo_key, issue_number, target_agent, scene_id, context_key,
                window_seconds, include_same_context=True, exclude_seq=exclude_seq)
            if _same:
                return "duplicate_key", _same

            _target_scene = str(scene_id or "").strip()
            _takeover = False
            _takeover_holder_seq = 0
            # Issue #6892：Issue 粒度在途互斥。目标为 issue 节点时，同单任意场景已有
            # 在途 issue 节点（running/dispatched/queued）即拒绝并结构化留痕；不占阶段
            # 守卫、不落事件，待旧节点终态后正常重派。返回 cross_channel_active 形态，
            # 复用既有 409 + existing_seq + queue 语义。
            # 本查询是审计/补漏：真正的原子互斥由随后的 claim_stage_guard（同单同阶段
            # 唯一约束）承担；此查询失败时 find_inflight_issue_node 返回 {} 放行，不误杀。
            if str(target_agent or "").strip().lower() == _ISSUE_NODE_AGENT:
                from src.domains.runtime.event_store import (
                    find_inflight_issue_node, make_stage_guard_holder)
                _inflight_issue = find_inflight_issue_node(
                    repo_key, f"#{issue_number}", exclude_seq=exclude_seq) or {}
                if _inflight_issue:
                    _inflight_scene = str(_inflight_issue.get("scene_id") or "").strip()
                    _handoff_rec = {}
                    if _target_scene and _inflight_scene != _target_scene:
                        from src.domains.runtime.event_store import (
                            find_cross_scene_handoff_for_scene)
                        _handoff_rec = find_cross_scene_handoff_for_scene(
                            repo_key, f"#{issue_number}", _target_scene,
                            holder_seq=int(_inflight_issue.get("seq") or 0))
                    if _handoff_rec:
                        _takeover = True
                        _takeover_holder_seq = int(_inflight_issue.get("seq") or 0)
                    else:
                        _holder = make_stage_guard_holder(
                            repo_key, f"#{issue_number}", _ISSUE_NODE_AGENT,
                            seq=_inflight_issue.get("seq") or 0,
                            created_at=_inflight_issue.get("created_at", ""),
                            event_type=_inflight_issue.get("event_type", ""),
                            status=_inflight_issue.get("status", ""))
                        # Issue #6892：标记互斥来源，调用方据此对 Issue 级在途互斥拒绝排队
                        # （排队会再落一个在途 issue 节点）。issue_updated 持有阶段守卫属
                        # #5119 跨通道等待，保留其排队语义，不标记为不可排队。
                        if str(_inflight_issue.get("event_type") or "") != "issue_updated":
                            _holder["mutex_reason"] = ISSUE_NODE_INFLIGHT_REASON
                        record_skip(
                            repo_key, issue_number, _ISSUE_NODE_AGENT,
                            ISSUE_NODE_INFLIGHT_REASON,
                            detail=(f"target={target_agent} "
                                    f"held_by_seq={_holder['seq']} "
                                    f"status={_holder['status']} "
                                    f"event_type={_holder['event_type']} "
                                    f"scene={_inflight_issue.get('scene_id', '')}"))
                        return "cross_channel_active", _holder
            # Issue #5119：跨通道阶段在跑互斥。issue_updated 落库侧已抢占同一张
            # event_active_guard；a2a 通道此前无条件豁免，导致双通道可各起一个
            # runtime。这里与 issue_updated 共用 claim_stage_guard：抢不到即复用已有
            # 执行（返回 cross_channel_active + holder），不再新建事件/任务。
            _issue_ref = f"#{issue_number}" if issue_number else "#0"
            _guard_claimed = False
            if target_agent and not _takeover:
                from src.domains.runtime.event_store import claim_stage_guard
                _guard_ok, _guard_holder = claim_stage_guard(
                    repo_key, _issue_ref, target_agent)
                if not _guard_ok:
                    # Issue #7613：只有 issue 阶段在同阶段被旧域占用且已明确移交到当前
                    # 派发场景时允许接管；其余阶段与冲突保持 409。
                    _holder_seq = int((_guard_holder or {}).get("seq") or 0)
                    _holder_scene = ""
                    _handoff_rec = {}
                    if (_target_scene and _holder_seq > 0
                            and str(target_agent or "").strip().lower()
                            == _ISSUE_NODE_AGENT):
                        from src.domains.runtime.event_store import find_event_by_seq
                        _holder_ev = find_event_by_seq(repo_key, _holder_seq) or {}
                        _holder_scene = str(_holder_ev.get("scene_id") or "").strip()
                        if _holder_scene != _target_scene:
                            from src.domains.runtime.event_store import (
                                find_cross_scene_handoff_for_scene)
                            _handoff_rec = find_cross_scene_handoff_for_scene(
                                repo_key, _issue_ref, _target_scene,
                                holder_seq=_holder_seq)
                    if _handoff_rec:
                        _takeover = True
                        _takeover_holder_seq = _holder_seq
                    else:
                        return "cross_channel_active", _guard_holder
                else:
                    _guard_claimed = True
            # Issue #4909：fingerprint 台账原子占位（唯一约束兜底并发同键双落库）。
            _fp_kind, _fp_info = "claimed", 0
            if fingerprint:
                from src.api.a2a_dispatch_idempotency import claim_dispatch_fingerprint
                _fp_kind, _fp_info = claim_dispatch_fingerprint(
                    repo_key, issue_number, target_agent, fingerprint)
                if _fp_kind == "duplicate":
                    if _guard_claimed:
                        from src.domains.runtime.event_store import release_event_guard
                        release_event_guard(repo_key, _issue_ref, target_agent, 0)
                    return "duplicate_fingerprint", _fp_info

            _takeover_snaps = []
            _takeover_reason = (f"cross-scene handoff takeover → "
                                f"{_target_scene or target_agent}")
            if _takeover:
                # Issue #7613：接管与收口、守卫绑定、新事件落库同一事务。先在同事务
                # 撤销旧域阶段守卫的占用并收口旧事件，随后新守卫绑定到本次 seq。
                from src.domains.runtime.event_store import (
                    claim_stage_guard_on_cursor,
                    close_inflight_events_for_handoff_on_cursor,
                )
                if fingerprint:
                    from src.api.a2a_dispatch_idempotency import (
                        release_dispatch_fingerprint)
                    _release_fp_on_fail = release_dispatch_fingerprint
                else:
                    _release_fp_on_fail = None
                try:
                    _tk_cursor = db.cursor()
                    _takeover_snaps = close_inflight_events_for_handoff_on_cursor(
                        _tk_cursor, repo_key, _issue_ref,
                        target_scene_id=_target_scene,
                        target_node=str(target_agent or "").strip(),
                        reason=_takeover_reason,
                        exclude_seqs=(int(exclude_seq or 0),) if exclude_seq else (),
                        agent_type=str(target_agent or "").strip(),
                        superseded_by_seq=0)
                    _tk_ok, _tk_holder = claim_stage_guard_on_cursor(
                        _tk_cursor, repo_key, _issue_ref, target_agent)
                    if not _tk_ok:
                        db.rollback()
                        if _release_fp_on_fail:
                            _release_fp_on_fail(repo_key, fingerprint)
                        _tk_holder = _tk_holder or {}
                        _tk_holder.setdefault("mutex_reason", ISSUE_NODE_INFLIGHT_REASON)
                        record_skip(
                            repo_key, issue_number, target_agent,
                            ISSUE_NODE_INFLIGHT_REASON,
                            detail=(f"takeover held by seq={int(_tk_holder.get('seq') or 0)} "
                                    f"status={_tk_holder.get('status', '')} "
                                    f"scene={_target_scene}"))
                        return "cross_channel_active", _tk_holder
                except Exception as _tk_err:
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    if _release_fp_on_fail:
                        _release_fp_on_fail(repo_key, fingerprint)
                    log.warning(f"A2A #7613: takeover closing failed "
                                f"issue=#{issue_number} agent={target_agent}: {_tk_err}")
                    return "cross_channel_active", {
                        "seq": int(_takeover_holder_seq or 0),
                        "agent": target_agent,
                        "status": "",
                        "mutex_reason": ISSUE_NODE_INFLIGHT_REASON,
                    }

            def _on_insert_7613(_c, _new_seq):
                from src.domains.runtime.event_store import (
                    bind_stage_guard_seq_on_cursor,
                    close_inflight_events_for_handoff_on_cursor,
                    stamp_superseded_by_seq_on_cursor,
                )
                _seqs = [int(s.get("seq") or 0) for s in _takeover_snaps
                         if int(s.get("seq") or 0) > 0]
                _excl = [int(_new_seq)]
                if exclude_seq:
                    _excl.append(int(exclude_seq))
                try:
                    _more = close_inflight_events_for_handoff_on_cursor(
                        _c, repo_key, _issue_ref,
                        target_scene_id=_target_scene,
                        target_node=str(target_agent or "").strip(),
                        reason=_takeover_reason,
                        exclude_seqs=tuple(_excl),
                        agent_type=str(target_agent or "").strip(),
                        superseded_by_seq=int(_new_seq))
                    _seqs = sorted(set(_seqs + [
                        int(s.get("seq") or 0) for s in _more
                        if int(s.get("seq") or 0) > 0]))
                    stamp_superseded_by_seq_on_cursor(_c, _seqs, int(_new_seq))
                    bind_stage_guard_seq_on_cursor(
                        _c, repo_key, _issue_ref, target_agent, int(_new_seq),
                        previous_seq=int(_takeover_holder_seq or 0))
                except Exception as _ie:
                    log.warning(f"A2A #7613: takeover on_insert failed "
                                f"issue=#{issue_number} agent={target_agent}: {_ie}")
                    raise

            try:
                seq = append_event(
                    repo_key=repo_key,
                    event_type="a2a_event",
                    title=title,
                    issue_id=f"#{issue_number}" if issue_number else "#0",
                    source="a2a",
                    agent_type=target_agent,
                    actor=actor,
                    summary=summary,
                    payload=payload,
                    status=status,
                    scene_id=scene_id,
                    entity_type=entity_type,
                    idempotency_key=idempotency_key,
                    on_insert=(_on_insert_7613 if _takeover else None),
                )
            except Exception:
                if fingerprint:
                    from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
                    release_dispatch_fingerprint(repo_key, fingerprint)
                if _guard_claimed:
                    from src.domains.runtime.event_store import release_event_guard
                    release_event_guard(repo_key, _issue_ref, target_agent, 0)
                raise
            if fingerprint and int(seq or 0) > 0:
                from src.api.a2a_dispatch_idempotency import bind_dispatch_fingerprint
                bind_dispatch_fingerprint(repo_key, fingerprint, seq, status=status)
            elif fingerprint and int(seq or 0) <= 0:
                from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
                release_dispatch_fingerprint(repo_key, fingerprint)
            if _guard_claimed:
                from src.domains.runtime.event_store import update_event_guard_seq, release_event_guard
                if int(seq or 0) > 0:
                    update_event_guard_seq(repo_key, _issue_ref, target_agent, int(seq))
                else:
                    release_event_guard(repo_key, _issue_ref, target_agent, 0)
            if _takeover and int(seq or 0) > 0:
                log.info(f"A2A #7613: cross-scene handoff takeover "
                         f"issue=#{issue_number} agent={target_agent} "
                         f"scene={_target_scene} seq={seq} "
                         f"closed={sorted({int(s.get('seq') or 0) for s in _takeover_snaps})}")
            return "ok", seq




def claim_stage_guard_or_record_override(repo_key: str, issue_number,
                                         target_agent: str) -> tuple:
    from src.domains.runtime.event_store import claim_stage_guard
    _iid = f"#{issue_number}" if issue_number else "#0"
    ok, holder = claim_stage_guard(repo_key, _iid, target_agent)
    if not ok:
        record_skip(
            repo_key, issue_number, target_agent,
            "force_stage_guard_override",
            detail=(f"force=true bypassed stage guard; held by "
                    f"seq={int((holder or {}).get('seq') or 0)} "
                    f"event_type={(holder or {}).get('event_type', '')} "
                    f"status={(holder or {}).get('status', '')}"))
    return ok, holder


def record_terminal_replay_skip(repo_key: str, issue_number, target_agent: str,
                                info: dict) -> str:
    from src.api.pipeline_constants import TERMINAL_EVENT_REPLAY_REASON
    _seq = int((info or {}).get("seq") or 0)
    _detail = (f"target={target_agent} seq={_seq} event_status={info.get('status', '')} "
               f"task_status={info.get('task_status', '')} "
               f"fingerprint={info.get('fingerprint', '')} "
               f"idempotency_key={info.get('idempotency_key', '')}")
    record_skip(repo_key, issue_number, target_agent, TERMINAL_EVENT_REPLAY_REASON, detail=_detail)
    return _detail


def record_skip(repo_key: str, issue_number, target_agent: str, reason: str,
                detail: str = ""):
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", reason, detail,
            issue_id=f"#{issue_number}" if issue_number else "")
    except Exception as _e:
        log.warning(f"A2A guard: record skip failed: {_e}")


def record_takeover_window(repo_key: str, issue_number, target_agent: str,
                           reason: str, detail: str = "") -> None:
    record_skip(repo_key, issue_number, target_agent,
                f"takeover_{reason}", detail=detail)

