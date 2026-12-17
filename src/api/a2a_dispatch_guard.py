"""A2A 派发门禁（Issue #1770）。

背景：同一 Issue 在下游（qa）审查 running 期间仍被重复派发上游（coding），
上游会话只能幂等空跑，浪费执行槽位（#2955 实证）。

本模块在 A2A 派发入口提供三段拦截 + 一段观测：
1. 下游 running 判定：目标 agent 的上游被派发时，若同 Issue 同场景存在
   running/dispatched 的下游事件 → 跳过本次派发；
2. 时间窗去重：issue + scene + target agent 在时间窗内已有 completed 派发
   → 重复派发丢弃；failed/cancelled/timeout 允许立即重试；
3. 活跃重复判定：同 Issue + 同场景 + 同目标 agent 在短窗内已存在
   running/dispatched 事件且上下文不同 → 跳过（force 可越过）；
4. 观测：同 Issue 同目标 agent 短时间窗内多次派发/跳过输出告警日志。

跳过均通过 ``event_skipped`` 审计表留痕（reason 可读），并返回结构化响应。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.repo_key import from_repo_key
from src.api.a2a_context import a2a_context_key

A2A_IDEMPOTENCY_WINDOW_SECONDS = int(os.getenv("A2A_IDEMPOTENCY_WINDOW_SECONDS", "120"))
A2A_DISPATCH_STORM_WINDOW_SECONDS = int(os.getenv("A2A_DISPATCH_STORM_WINDOW_SECONDS", "600"))
A2A_DISPATCH_STORM_THRESHOLD = int(os.getenv("A2A_DISPATCH_STORM_THRESHOLD", "2"))

# Issue #5220：A2A 派发 coding 前的「同技能 + 同根因」在途复核。
# 命中同根因（技能 + 类别 + 关键词同时达阈值）→ 归并，仅保留一条开发链；
# 边界不明确（同技能/同类别 + 部分关键词重合）→ 仅标注潜在关联，不阻断派发；
# 候选查询失败/超时 → fail-open 放行，不误杀正常派发。
A2A_ROOT_CAUSE_WINDOW_SECONDS = int(os.getenv("A2A_ROOT_CAUSE_WINDOW_SECONDS", "3600"))
A2A_ROOT_CAUSE_KEYWORD_THRESHOLD = int(os.getenv("A2A_ROOT_CAUSE_KEYWORD_THRESHOLD", "2"))
A2A_ROOT_CAUSE_MERGE_REASON = "duplicate_root_cause"
A2A_ROOT_CAUSE_ANNOTATION_PREFIX = "[在途复核]"
# MR !3138 第 1 轮 B2 数值占位（docs/issue-5220/pending-values.md）：
# <undecided: 需要根因缓存命中窗口的访问间隔实测；60s 为临时工作值>
_ROOT_CAUSE_CACHE_TTL_SECONDS = int(os.getenv("A2A_ROOT_CAUSE_CACHE_TTL_SECONDS", "60"))
_ROOT_CAUSE_CACHE = {}

# Issue #6892：Issue 粒度在途互斥。目标为 issue 节点时，同单任意场景已有在途
# issue 节点即拒绝新派发——否则跨流水线移交后旧节点悬挂 + 接收方再派发会形成同单
# 双 issue 节点并行。旧节点终态后正常重派不受影响。
ISSUE_NODE_INFLIGHT_REASON = "issue_node_inflight_mutex"
_ISSUE_NODE_AGENT = "issue"

# running/dispatched 视为活跃；queued 走 #1667 排队语义，不计入下游 running 判定。
_ACTIVE_STATUS = ("running", "dispatched")
# 仅 completed 计入时间窗去重；failed/cancelled/timeout 属失败/取消，应允许立即重试。
_WINDOW_DEDUP_STATUS = ("completed",)


def _parse_ts(value):
    """解析 events.created_at，统一为 UTC aware datetime（失败返回 None）。

    存储层时间口径（MySQL CST 墙钟 / SQLite UTC）由
    ``time_utils.normalize_event_time`` 按 ``_db_backend()`` 分流承担——禁止在
    本模块内写死 ``+8h``（Issue #512 / #1487 同构回归）。已带时区的输入交给
    ``normalize_event_time`` 后原样转 UTC，不二次偏移。
    """
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        raw = value.isoformat()
    else:
        raw = str(value or "").strip()
    if not raw:
        return None
    from src.api.time_utils import normalize_event_time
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
    """``seq`` 是否即被排除的源事件（精确等值，0/空表示不过滤）。"""
    if not exclude_seq:
        return False
    try:
        return int(seq or 0) == int(exclude_seq)
    except (TypeError, ValueError):
        return False


def resolve_scene(repo_key: str, issue_number) -> tuple:
    """返回 Issue 当前场景 (scene_id, nodes)。解析失败返回 ("default", [])。"""
    scene_id = "default"
    try:
        from src.api.session_store import get_issue_scene
        _sid, _ = get_issue_scene(repo_key, f"#{issue_number}")
        scene_id = _sid or "default"
    except Exception as _e:
        log.warning(f"A2A guard: resolve issue scene failed: {_e}")
    nodes = []
    try:
        from src.api.pipeline_config import get_pipeline_config
        _cfg = get_pipeline_config(scene_id, repo_key=repo_key) or {}
        nodes = _cfg.get("nodes") or []
    except Exception as _e:
        log.warning(f"A2A guard: resolve pipeline nodes failed: {_e}")
    return scene_id, nodes


def pipeline_order(nodes: list) -> list:
    """按 nodes 顺序（兼容 next 链）返回节点 id 顺序。"""
    ids = [str(n.get("id") or "").strip() for n in nodes if str(n.get("id") or "").strip()]
    if not ids:
        return []
    nxt = {str(n.get("id") or "").strip(): str(n.get("next") or "").strip()
           for n in nodes if str(n.get("id") or "").strip()}
    # 优先从无前驱节点沿 next 链走，得到真实顺序；链不完整时退回声明顺序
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
    """归一化 scene_id：None/空白统一为 ''（'' 兼容历史无场景事件行）。"""
    return str(scene_id or "").strip()


def _query_active_events(repo_key: str, issue_id: str,
                         statuses=_ACTIVE_STATUS):
    """同 Issue 的活跃 a2a_event 行（events 归 runtime 域，语句在 owner public）。"""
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
    """收集同 Issue 同场景、流水线顺序在目标 agent 之后的事件行。"""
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
    """目标 agent 为上游且同 Issue 同场景存在 running 下游事件时返回该事件。

    返回 ``{"seq", "agent", "status", "created_at", "blocking_seqs"}``；无命中
    返回 ``{}``。``blocking_seqs`` 为排队补派须等待的全部前序：既含 running/
    dispatched 下游，也含同 Issue 同场景已在排队的下游（与 drain 的活跃语义对齐，
    避免同一 drain 轮次把排队下游与新入队事件一起补派，Issue #1973 复审残留 1）。
    ``nodes`` 为空（场景未配置/解析失败）时门禁静默失效——此处显式告警，
    便于排查「配置缺失导致误放行」而非无痕。

    Issue #1948 / #1973：``exclude_seq`` 为本次调用的发起方自身事件 seq。调用方
    （如下游 qa 打回上游 coding）自身 running 事件不应被判定为「下游 running」，
    否则反向派发会被自锁跳过。仅按该 seq 精确排除，其余下游 running 仍照常拦截
    （#1770 防抖语义不退化）。
    """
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
    # Issue #1973 复审残留 1：同 Issue 同场景已在排队的下游也必须纳入阻塞集合，
    # 否则它既不在 running 门禁里，也不会被 drain 与新入队事件区分开。
    _queued_blocking = _collect_downstream(
        repo_key, issue_number, target_agent, scene_id, order, target_idx,
        _exclude_seq, ("queued",))
    _blocking_seqs = sorted({int(_b["seq"] or 0)
                             for _b in _blocking + _queued_blocking} - {0})
    # 同一 Issue 可能存在多个活跃下游事件：排队必须等待全部终态，只等最新一个
    # 会在更早的下游仍 running 时提前补派（#1973 复审 a）。seq 仍返回最新一条，
    # 兼容既有响应字段；blocking_seqs 供 drain/reconcile 全量核对。
    return dict(_blocking[0], blocking_seqs=_blocking_seqs)


def find_window_duplicate(repo_key: str, issue_number, target_agent: str,
                          scene_id: str, window_seconds: int | None = None,
                          exclude_seq: int = 0,
                          idempotency_key: str = "") -> dict:
    """同 Issue + 同场景 + 同目标 agent 在时间窗内已有 completed 派发时返回该记录。

    仅 ``completed`` 计入窗口去重：``failed`` / ``cancelled`` / ``timeout`` 属失败或
    取消，应允许立即重试（Issue #1770 审查 P2）。running/dispatched/queued 由活跃
    门禁与 #1667 排队语义处理，不在此重复拦截。

    ``exclude_seq`` 指定一行的 seq 精确跳过（手动补发排除源事件自身，默认 0 不过滤；
    异源候选仍照常拦截）。

    Issue #5202：幂等键/轮次纳入窗口判据。``idempotency_key`` 已知时按其中的
    ``qa-r<N>`` 取轮次；仅同轮候选计入重复，不同轮次（r5→r6）合法放行，避免把
    更早轮次 ``completed`` 误判为重复而阻断新轮复测。轮次读取与 event_store 读侧
    同口径（payload 显式字段 / 幂等键 / context / result / summary）。

    返回 ``{"seq", "created_at", "status"}``；无命中返回 ``{}``。
    """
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


def find_active_duplicate(repo_key: str, issue_number, target_agent: str,
                          scene_id: str, context_key: str = "",
                          window_seconds: int | None = None,
                          include_same_context: bool = False,
                          exclude_seq: int = 0) -> dict:
    """同 Issue + 同场景 + 同目标 agent 在短窗内存在活跃事件时返回该事件。

    默认仅命中「请求上下文键非空且与活跃事件上下文不同」的场景（Issue #1770
    审查 P3：同 issue+scene+agent 活跃时不再另建第二个事件空跑）；同上下文重复
    仍交由 #1667 ``duplicate_a2a`` 处理以保留其 ``original_event`` 响应。
    ``include_same_context=True`` 供原子落库复查使用（并发同键只允许落一行）。
    ``exclude_seq`` 指定一行的 seq 精确跳过（手动补发排除源事件自身，默认 0 不过滤；
    异源候选仍照常拦截）。

    返回 ``{"seq", "agent", "status", "created_at"}``；无命中返回 ``{}``。
    """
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
    """时间窗键 = issue + scene + target agent + 时间窗分桶（可读前缀便于排查）。

    仅用于观测/排查；实际去重以 ``find_window_duplicate`` 的 created_at 时间窗为准，
    因此响应字段命名为 ``window_key`` 而非 ``idempotency_key``（Issue #1770 审查 P1）。
    """
    window = A2A_IDEMPOTENCY_WINDOW_SECONDS if window_seconds is None else window_seconds
    bucket = int(_utc_now().timestamp() // max(window, 1))
    raw = f"{str(issue_number).lstrip('#')}|{scene_id or ''}|{target_agent}|{window}|{bucket}"
    return "a2a:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def detect_dispatch_storm(repo_key: str, issue_number, target_agent: str,
                          upcoming: int = 1, window_seconds: int | None = None) -> dict:
    """短时间窗内同 Issue + 同目标 agent 多次派发/跳过 → 告警日志（可观测）。

    ``count`` 含本次即将发生的派发（upcoming）与窗口内 ``event_skipped`` 跳过
    次数——跳过路径不落 events，若不纳入跳过计数则反复跳过永不告警
    （Issue #1770 审查 P5）。返回 ``{"count", "alerted", "window"}``。
    """
    window = A2A_DISPATCH_STORM_WINDOW_SECONDS if window_seconds is None else window_seconds
    cutoff = _utc_now() - timedelta(seconds=max(window, 1))
    count = 0
    try:
        from src.domains.runtime import public as _runtime_public
        # 两条独立统计（events 派发数 / event_skipped 跳过数）：失败一起归零，
        # 与原「同一 try 包两条语句」的降级口径一致，不出现半份计数。
        rows = _runtime_public.a2a_storm_event_times(
            repo_key, f"#{issue_number}", target_agent)
        # 跳过路径不写 events：把 event_skipped 同窗口跳过次数纳入统计。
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


def append_guarded_a2a_event(repo_key: str, issue_number, target_agent: str,
                             scene_id: str, *, title: str, summary: str,
                             payload: dict, actor: str = "", status: str = "running",
                             context_key: str = "", idempotency_key: str = "",
                             fingerprint: str = "",
                             window_seconds: int | None = None,
                             exclude_seq: int = 0, entity_type: str = ""):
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

    Issue #4909：``fingerprint`` 非空时在落库前做台账原子占位
    （``UNIQUE(repo_key, fingerprint)``），成功后绑定本次事件 seq；落库失败释放
    占位，避免空占位在窗口内阻塞后续派发。
    """
    from src.kernel.session_manager import db_lock
    from src.api.event_store import append_event
    with db_lock:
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
        # Issue #6892：Issue 粒度在途互斥。目标为 issue 节点时，同单任意场景已有
        # 在途 issue 节点（running/dispatched/queued）即拒绝并结构化留痕；不占阶段
        # 守卫、不落事件，待旧节点终态后正常重派。返回 cross_channel_active 形态，
        # 复用既有 409 + existing_seq + queue 语义。
        # 本查询是审计/补漏：真正的原子互斥由随后的 claim_stage_guard（同单同阶段
        # 唯一约束）承担；此查询失败时 find_inflight_issue_node 返回 {} 放行，不误杀。
        if str(target_agent or "").strip().lower() == _ISSUE_NODE_AGENT:
            from src.api.event_store import (
                find_inflight_issue_node, make_stage_guard_holder)
            _inflight_issue = find_inflight_issue_node(
                repo_key, f"#{issue_number}", exclude_seq=exclude_seq) or {}
            if _inflight_issue:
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
        if target_agent:
            from src.api.event_store import claim_stage_guard
            _guard_ok, _guard_holder = claim_stage_guard(
                repo_key, _issue_ref, target_agent)
            if not _guard_ok:
                return "cross_channel_active", _guard_holder
            _guard_claimed = True
        # Issue #4909：fingerprint 台账原子占位（唯一约束兜底并发同键双落库）。
        _fp_kind, _fp_info = "claimed", 0
        if fingerprint:
            from src.api.a2a_dispatch_idempotency import claim_dispatch_fingerprint
            _fp_kind, _fp_info = claim_dispatch_fingerprint(
                repo_key, issue_number, target_agent, fingerprint)
            if _fp_kind == "duplicate":
                if _guard_claimed:
                    from src.api.event_store import release_event_guard
                    release_event_guard(repo_key, _issue_ref, target_agent, 0)
                return "duplicate_fingerprint", _fp_info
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
            )
        except Exception:
            if fingerprint:
                from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
                release_dispatch_fingerprint(repo_key, fingerprint)
            if _guard_claimed:
                from src.api.event_store import release_event_guard
                release_event_guard(repo_key, _issue_ref, target_agent, 0)
            raise
        if fingerprint and int(seq or 0) > 0:
            from src.api.a2a_dispatch_idempotency import bind_dispatch_fingerprint
            bind_dispatch_fingerprint(repo_key, fingerprint, seq, status=status)
        elif fingerprint and int(seq or 0) <= 0:
            from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
            release_dispatch_fingerprint(repo_key, fingerprint)
        if _guard_claimed:
            from src.api.event_store import update_event_guard_seq, release_event_guard
            if int(seq or 0) > 0:
                update_event_guard_seq(repo_key, _issue_ref, target_agent, int(seq))
            else:
                release_event_guard(repo_key, _issue_ref, target_agent, 0)
        return "ok", seq


def claim_stage_guard_or_record_override(repo_key: str, issue_number,
                                         target_agent: str) -> tuple:
    """Issue #5119 P1：``force=true`` 路径的阶段守卫处理。

    force 语义允许人工越过门禁，但不得静默复现「双通道同阶段重叠」：
    - 抢到守卫 → 返回 ``(True, holder)``，调用方落库后回填 seq，供后续非 force
      派发感知；
    - 抢不到（已有 issue_updated/a2a 在跑）→ 显式写 ``event_skipped``
      （reason=``force_stage_guard_override``）记录豁免后再强制派发，保留可审计性。
    """
    from src.api.event_store import claim_stage_guard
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
    """终态重放静默跳过 + 审计（Issue #2508）。

    返回写审计的 reason 明细，调用方直接用于日志/响应。failed/timeout 的
    重试语义由 ``event_store.find_terminal_event_replay`` 的终态集合保证，
    不在此处分支。终态双检统一在 ``run_a2a_dispatch`` 入口执行（正常 A2A 与
    排队 drain 共用同一派发出口），故守卫侧不再维护重复的查询包装。
    """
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
    """跳过审计留痕（event_skipped，reason 可读，供流水线页/排查查询）。"""
    try:
        from src.api.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", reason, detail,
            issue_id=f"#{issue_number}" if issue_number else "")
    except Exception as _e:
        log.warning(f"A2A guard: record skip failed: {_e}")


def record_takeover_window(repo_key: str, issue_number, target_agent: str,
                           reason: str, detail: str = "") -> None:
    """Issue #4360：接管窗口 hold/window_passed 审计留痕。"""
    record_skip(repo_key, issue_number, target_agent,
                f"takeover_{reason}", detail=detail)


# ---------------------------------------------------------------------------
# Issue #5220：A2A 派发 coding 前「同技能 + 同根因」在途复核
# ---------------------------------------------------------------------------

# 反馈正文里的根因元数据（`skill=<name>` / `category=<name>`，兼容中英文逗号/空格）。
_SKILL_ANNOTATION_RE = re.compile(
    r"(?:^|[\s,，;；|(（])skill\s*=\s*([A-Za-z0-9_.\-]+)", re.IGNORECASE)
_CATEGORY_ANNOTATION_RE = re.compile(
    r"(?:^|[\s,，;；|(（])category\s*=\s*([A-Za-z0-9_.\-]+)", re.IGNORECASE)
# 根因关键词：ASCII 代码实体（模块名/路径/协议词）与数字（错误码/端口/ID）。
_KEYWORD_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.\-/]{1,}|\d{2,}")
_KEYWORD_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "that", "this", "are", "was",
    "issue", "issues", "feedback", "user", "agent", "skill", "category",
    "source", "a2a", "pr", "http", "https", "www", "com", "github", "gitcode",
    "true", "false", "none", "null", "json", "url", "html", "id",
})
# 归并判定需要「明确同根因」；仅当双方都带技能或类别元数据时才有可能归并。
_ROOT_CAUSE_SAME_LABEL = "same"
_ROOT_CAUSE_POTENTIAL_LABEL = "potential"
_CLOSED_ISSUE_STATES = frozenset({"closed", "cancelled", "canceled", "done", "completed"})
# MR !3138 第 1 轮 B2 数值占位（docs/issue-5220/pending-values.md）：
# <undecided: 需要 PR 扫描页数/兄弟 issue 数/在途查询耗时的实测分布；5/200/8 为临时工作值>
_OPEN_PR_SCAN_MAX_PAGES = int(os.getenv("A2A_OPEN_PR_SCAN_MAX_PAGES", "5"))
_SIBLING_ISSUE_SCAN_LIMIT = int(os.getenv("A2A_SIBLING_ISSUE_SCAN_LIMIT", "200"))
_INFLIGHT_FETCH_TIMEOUT_SECONDS = float(os.getenv("A2A_INFLIGHT_FETCH_TIMEOUT_SECONDS", "8"))
_ROOT_CAUSE_ANNOTATED_CACHE = set()
# <undecided: 需要标注缓存键基数峰值实测；500 为临时工作值>
_ROOT_CAUSE_ANNOTATED_CACHE_CAP = int(os.getenv("A2A_ROOT_CAUSE_ANNOTATED_CACHE_CAP", "500"))
# MR !3138 第 2 轮 B2 数值占位（docs/issue-5220/pending-values.md）：
# <undecided: 需要在途根因缓存键基数峰值实测（现策略为超限整表清空）；1000 为临时工作值>
_ROOT_CAUSE_CACHE_MAX_ENTRIES = int(os.getenv("A2A_ROOT_CAUSE_CACHE_MAX_ENTRIES", "1000"))


def _strip_hash(value) -> str:
    return str(value or "").strip().lstrip("#")


def root_cause_window_seconds() -> int:
    """在途复核时间窗（默认 3600s，可经 A2A_ROOT_CAUSE_WINDOW_SECONDS 覆盖）。"""
    raw = str(os.getenv("A2A_ROOT_CAUSE_WINDOW_SECONDS") or "").strip()
    if not raw:
        return A2A_ROOT_CAUSE_WINDOW_SECONDS
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"invalid A2A_ROOT_CAUSE_WINDOW_SECONDS {raw!r}, fallback to "
                    f"{A2A_ROOT_CAUSE_WINDOW_SECONDS}")
        return A2A_ROOT_CAUSE_WINDOW_SECONDS
    if val < 1:
        log.warning("A2A_ROOT_CAUSE_WINDOW_SECONDS below 1, clamped to 1")
        return 1
    return val


def root_cause_keyword_threshold() -> int:
    """根因关键词重合阈值（默认 2，可经 A2A_ROOT_CAUSE_KEYWORD_THRESHOLD 覆盖）。"""
    raw = str(os.getenv("A2A_ROOT_CAUSE_KEYWORD_THRESHOLD") or "").strip()
    if not raw:
        return A2A_ROOT_CAUSE_KEYWORD_THRESHOLD
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"invalid A2A_ROOT_CAUSE_KEYWORD_THRESHOLD {raw!r}, fallback to "
                    f"{A2A_ROOT_CAUSE_KEYWORD_THRESHOLD}")
        return A2A_ROOT_CAUSE_KEYWORD_THRESHOLD
    return max(val, 1)


def root_cause_review_enabled() -> bool:
    """总开关（默认开启；A2A_ROOT_CAUSE_REVIEW=0/false/off/no 关闭）。"""
    raw = str(os.getenv("A2A_ROOT_CAUSE_REVIEW", "1") or "").strip().lower()
    return raw not in ("0", "false", "off", "no", "disabled")


def extract_root_cause_signature(title, body, skill_name: str = "") -> dict:
    """从标题/正文提取根因签名：技能 + 类别 + ASCII 代码实体关键词集合。"""
    text = f"{title or ''}\n{body or ''}"
    skill = str(skill_name or "").strip()
    if not skill:
        m = _SKILL_ANNOTATION_RE.search(text)
        skill = m.group(1) if m else ""
    m = _CATEGORY_ANNOTATION_RE.search(text)
    category = m.group(1) if m else ""
    keywords = set()
    _meta_tokens = {skill.lower(), category.lower()} - {""}
    for raw in _KEYWORD_TOKEN_RE.findall(text):
        tok = str(raw or "").strip().lower().strip("./-")
        if len(tok) < 2 or tok in _KEYWORD_STOPWORDS or tok in _meta_tokens:
            continue
        keywords.add(tok)
    return {"skill": skill.lower(), "category": category.lower(),
            "keywords": keywords}


def match_root_cause(sig_a: dict, sig_b: dict, threshold: int) -> str:
    """判定两个签名是否同根因（same）/ 潜在关联（potential）/ 无匹配（""）。

    same 必须同时满足：技能相同 + 类别相同 + 关键词重合 >= 阈值。
    potential：技能相同或类别相同且有关键词重合，或关键词强重合（阈值+1）。
    """
    skill_equal = bool(sig_a.get("skill")) and sig_a["skill"] == sig_b.get("skill")
    category_equal = bool(sig_a.get("category")) and \
        sig_a["category"] == sig_b.get("category")
    overlap = set(sig_a.get("keywords") or ()) & set(sig_b.get("keywords") or ())
    if skill_equal and category_equal and len(overlap) >= threshold:
        return _ROOT_CAUSE_SAME_LABEL
    if (skill_equal or category_equal) and overlap:
        return _ROOT_CAUSE_POTENTIAL_LABEL
    if len(overlap) >= threshold + 1:
        return _ROOT_CAUSE_POTENTIAL_LABEL
    return ""


def _candidate_view(kind: str, number, title, verdict: str, overlap,
                    repo_key: str = "") -> dict:
    _num = int(number or 0)
    _full = from_repo_key(repo_key) if repo_key else ""
    # Issue #6267：归并目标单必须携带全限定引用（owner/repo#N），接收侧按
    # repo_key 限定查询，避免仅凭裸编号命中同名占位单；无 repo_key 时回退旧形态。
    _tag = "PR " if kind == "pr" else ""
    _ref = f"{_tag}{_full}#{_num}" if _full else f"{_tag}#{_num}"
    return {
        "kind": kind,
        "number": _num,
        "title": str(title or ""),
        "ref": _ref,
        "repo_key": str(repo_key or ""),
        "repo": _full,
        "match": verdict,
        "overlap": sorted(str(x) for x in (overlap or ())),
    }


def _collect_inflight_open_prs(client, window_seconds: int) -> list:
    """目标仓库近时间窗新建的 open PR（失败抛异常，由外层 fail-open）。"""
    resp = client.list_prs(state="open", max_pages=_OPEN_PR_SCAN_MAX_PAGES)
    if isinstance(resp, dict):
        raise RuntimeError(f"list_prs failed: {resp.get('error') or resp}")
    cutoff = _utc_now() - timedelta(seconds=window_seconds)
    out = []
    for pr in resp or []:
        if not isinstance(pr, dict):
            continue
        dt = _parse_ts(pr.get("created_at") or pr.get("created") or
                       pr.get("updated_at"))
        if dt is None or dt < cutoff:
            continue
        out.append({
            "number": pr.get("number") or pr.get("iid") or 0,
            "title": pr.get("title") or "",
            "body": pr.get("body") or "",
            "head": pr.get("head") or "",
        })
    return out


def _collect_inflight_sibling_issues(repo_key: str, issue_number,
                                     window_seconds: int) -> list:
    """同仓库近时间窗的未合并兄弟 Issue（运行库 best-effort）。"""
    num = _strip_hash(issue_number)
    cutoff = _utc_now() - timedelta(seconds=window_seconds)
    # A11：issue 表归 runtime 域，src/api 不再 `cursor_for("runtime")` 裸读，
    # 统一走 runtime 域 public 只读入口（窗口/状态过滤留在调用方语义层）。
    try:
        from src.domains.runtime import public as runtime_public
        rows = runtime_public.sibling_issues_recent(
            repo_key, num, _SIBLING_ISSUE_SCAN_LIMIT)
    except Exception as e:
        raise RuntimeError(f"sibling issue scan failed: {e}") from e
    out = []
    for r in rows:
        status = str(r.get("status") or "")
        if status.strip().lower() in _CLOSED_ISSUE_STATES:
            continue
        dt = _parse_ts(r.get("created_at"))
        if dt is None or dt < cutoff:
            continue
        out.append({
            "number": r.get("issue_number"),
            "title": r.get("title") or "",
            "body": r.get("description") or "",
        })
    return out


def _fetch_inflight_root_cause_candidates(repo_key: str, issue_number,
                                           window_seconds: int) -> dict:
    """读取本 Issue 标题/正文 + 近窗 open PR + 未合并兄弟 Issue（best-effort）。"""
    from src.domains.mgmt.public import get_repo_token_with_refresh
    token = get_repo_token_with_refresh(repo_key) or ""
    if not token:
        raise RuntimeError("no repo token for in-flight review")
    from src.domains.runtime.vcs.api_client import create_client, _native_issue_number
    client = create_client(repo_key, token)
    num = _native_issue_number(_strip_hash(issue_number))
    issue = client.get_issue(num, timeout=_INFLIGHT_FETCH_TIMEOUT_SECONDS)
    if not isinstance(issue, dict) or issue.get("error"):
        raise RuntimeError(f"get_issue failed: {(issue or {}).get('error')}")
    return {
        "issue_number": num,
        "title": issue.get("title") or "",
        "body": issue.get("body") or "",
        "open_prs": _collect_inflight_open_prs(client, window_seconds),
        "siblings": _collect_inflight_sibling_issues(
            repo_key, issue_number, window_seconds),
    }


def find_inflight_root_cause_duplicate(repo_key: str, issue_number,
                                       target_agent: str, skill_name: str = "",
                                       window_seconds: int | None = None,
                                       threshold: int | None = None,
                                       candidate_reader=None,
                                       issue_title: str = "",
                                       issue_body: str = "") -> dict:
    """在途「同技能 + 同根因」复核。

    仅对目标 agent = coding 生效。返回：
    - ``{"verdict": "merge", "duplicate": {...}, "candidates": [...]}``：命中同根因，
      调用方应归并（返回 skipped、不派发、不建第二条开发链）；
    - ``{"verdict": "related", "related_issues": [...]}``：边界不明确，仅标注潜在关联；
    - ``{"verdict": "none"}`` 或 ``{"degraded": True}``：放行。

    候选查询失败一律 fail-open（返回 degraded，不阻断正常派发）。
    """
    if str(target_agent or "").strip().lower() != "coding":
        return {"verdict": "none", "skipped_review": "not_coding"}
    if not root_cause_review_enabled():
        return {"verdict": "none", "skipped_review": "disabled"}
    window = root_cause_window_seconds() if window_seconds is None else int(window_seconds)
    if window <= 0:
        return {"verdict": "none", "skipped_review": "window_disabled"}
    limit = root_cause_keyword_threshold() if threshold is None else max(int(threshold), 1)

    cache_key = None
    if candidate_reader is None:
        cache_key = (repo_key, _strip_hash(issue_number),
                     str(skill_name or "").strip().lower(), window, limit)
        cached = _ROOT_CAUSE_CACHE.get(cache_key)
        if cached and cached[0] > _utc_now().timestamp():
            return dict(cached[1])

    reader = candidate_reader or _fetch_inflight_root_cause_candidates
    try:
        data = reader(repo_key, issue_number, window)
    except Exception as e:
        log.warning(
            "A2A root-cause: in-flight candidate query failed (fail-open) "
            "repo=%s issue=#%s target=%s: %s",
            repo_key, issue_number, target_agent, e)
        return {"verdict": "none", "degraded": True, "error": str(e)[:240]}
    if not isinstance(data, dict):
        return {"verdict": "none", "degraded": True, "error": "invalid candidate data"}

    # 根因技能以 Issue 正文中的反馈元数据为准（派发 skill_name 是目标技能，
    # 例如 implementation，并不等于反馈来源 skill）；正文缺元数据时才回退。
    self_sig = extract_root_cause_signature(
        issue_title or data.get("title"),
        issue_body or data.get("body"))
    if not self_sig["skill"] and skill_name:
        self_sig["skill"] = str(skill_name).strip().lower()
    merged, related = [], []
    for pr in data.get("open_prs") or []:
        sig = extract_root_cause_signature(pr.get("title"), pr.get("body"))
        verdict = match_root_cause(self_sig, sig, limit)
        if not verdict:
            continue
        item = _candidate_view("pr", pr.get("number"), pr.get("title"),
                               verdict, sig["keywords"] & self_sig["keywords"],
                               repo_key=repo_key)
        (merged if verdict == _ROOT_CAUSE_SAME_LABEL else related).append(item)
    for sib in data.get("siblings") or []:
        if _strip_hash(sib.get("number")) == _strip_hash(issue_number):
            continue
        sig = extract_root_cause_signature(sib.get("title"), sib.get("body"))
        verdict = match_root_cause(self_sig, sig, limit)
        if not verdict:
            continue
        item = _candidate_view("issue", sib.get("number"), sib.get("title"),
                               verdict, sig["keywords"] & self_sig["keywords"],
                               repo_key=repo_key)
        (merged if verdict == _ROOT_CAUSE_SAME_LABEL else related).append(item)

    if merged:
        # 优先复用在途 PR（已有交付），其次挂靠兄弟 Issue。
        merged.sort(key=lambda x: (0 if x["kind"] == "pr" else 1, -int(x["number"] or 0)))
        result = {"verdict": "merge", "duplicate": merged[0],
                  "candidates": merged, "skill": self_sig["skill"],
                  "category": self_sig["category"]}
    elif related:
        result = {"verdict": "related", "related_issues": related,
                  "skill": self_sig["skill"], "category": self_sig["category"]}
    else:
        result = {"verdict": "none"}
    if cache_key is not None and result.get("verdict") != "none":
        _ROOT_CAUSE_CACHE[cache_key] = (
            _utc_now().timestamp() + _ROOT_CAUSE_CACHE_TTL_SECONDS, dict(result))
        # MR !3138 第 2 轮 B2 数值占位（docs/issue-5220/pending-values.md）：
        # <undecided: 需要在途根因缓存键基数峰值实测（现策略为超限整表清空）>
        if len(_ROOT_CAUSE_CACHE) > _ROOT_CAUSE_CACHE_MAX_ENTRIES:
            _ROOT_CAUSE_CACHE.clear()
    return result


def _annotate_potential_related(repo_key: str, issue_number, related: list) -> str:
    """边界不明确：在 Issue 评论标注「可能与 #N 相关」（best-effort、进程内幂等）。"""
    refs = [str((item or {}).get("ref") or "").strip()
            for item in (related or []) if str((item or {}).get("ref") or "").strip()]
    if not refs:
        return ""
    num = _strip_hash(issue_number)
    cache_key = (repo_key, num, tuple(sorted(set(refs))))
    if cache_key in _ROOT_CAUSE_ANNOTATED_CACHE:
        return ""
    text = (f"{A2A_ROOT_CAUSE_ANNOTATION_PREFIX} 可能与 "
            + "、".join(sorted(set(refs)))
            + " 相关（同技能/同根因关键词部分重合，边界不明确），未强制归并；"
              "本 Issue 正常派发。")
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        token = get_repo_token_with_refresh(repo_key) or ""
        if not token:
            return ""
        from src.domains.runtime.vcs.api_client import create_client, _native_issue_number
        client = create_client(repo_key, token)
        client.post_issue_comment(_native_issue_number(num), text)
    except Exception as e:
        log.warning(f"A2A root-cause: annotate related issues failed (best-effort) "
                    f"repo={repo_key} issue=#{num}: {e}")
        return ""
    if len(_ROOT_CAUSE_ANNOTATED_CACHE) >= _ROOT_CAUSE_ANNOTATED_CACHE_CAP:
        _ROOT_CAUSE_ANNOTATED_CACHE.clear()
    _ROOT_CAUSE_ANNOTATED_CACHE.add(cache_key)
    return text


def guard_inflight_root_cause_dispatch(repo_key: str, issue_number,
                                       target_agent: str, skill_name: str = "",
                                       window_seconds: int | None = None,
                                       threshold: int | None = None,
                                       candidate_reader=None,
                                       issue_title: str = "",
                                       issue_body: str = "") -> dict:
    """派发入口调用：复核 + 命中归并留痕 / 边界标注，返回判定结果。"""
    info = find_inflight_root_cause_duplicate(
        repo_key, issue_number, target_agent, skill_name=skill_name,
        window_seconds=window_seconds, threshold=threshold,
        candidate_reader=candidate_reader,
        issue_title=issue_title, issue_body=issue_body)
    verdict = str((info or {}).get("verdict") or "")
    if verdict == "merge":
        dup = info.get("duplicate") or {}
        detail = (f"target={target_agent} kind={dup.get('kind', '')} "
                  f"number={dup.get('number', 0)} ref={dup.get('ref', '')} "
                  f"skill={info.get('skill', '')} category={info.get('category', '')} "
                  f"overlap={','.join(dup.get('overlap') or [])}")
        record_skip(repo_key, issue_number, target_agent,
                    A2A_ROOT_CAUSE_MERGE_REASON, detail=detail)
        log.info(
            "A2A root-cause: duplicate in-flight chain folded repo=%s issue=#%s "
            "target=%s duplicate=%s", repo_key, issue_number, target_agent,
            dup.get("ref", ""))
    elif verdict == "related":
        refs = ",".join(str((x or {}).get("ref") or "")
                        for x in (info.get("related_issues") or []))
        log.info(
            "A2A root-cause: potential related in-flight delivery repo=%s issue=#%s "
            "target=%s related=%s (annotation only)", repo_key, issue_number,
            target_agent, refs)
        _annotate_potential_related(repo_key, issue_number,
                                    info.get("related_issues") or [])
    return info
