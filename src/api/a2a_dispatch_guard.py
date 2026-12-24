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
from datetime import datetime, timedelta, timezone

from src.kernel.config import log
from src.kernel.a2a_context import a2a_context_key

A2A_IDEMPOTENCY_WINDOW_SECONDS = int(os.getenv("A2A_IDEMPOTENCY_WINDOW_SECONDS", "120"))
A2A_DISPATCH_STORM_WINDOW_SECONDS = int(os.getenv("A2A_DISPATCH_STORM_WINDOW_SECONDS", "600"))
A2A_DISPATCH_STORM_THRESHOLD = int(os.getenv("A2A_DISPATCH_STORM_THRESHOLD", "2"))

# Issue #6892：Issue 粒度在途互斥。目标为 issue 节点时，同单任意场景已有在途
# issue 节点即拒绝新派发——否则跨流水线移交后旧节点悬挂 + 接收方再派发会形成同单
# 双 issue 节点并行。旧节点终态后正常重派不受影响。
ISSUE_NODE_INFLIGHT_REASON = "issue_node_inflight_mutex"
_ISSUE_NODE_AGENT = "issue"

# Issue #7120：同 Issue 编码在途互斥。排队中的编码事件不占阶段守卫，新的非排队
# 编码派发会通过守卫并落成第二条事件，排队事件 drain 后形成两个编码会话并行。
# 命中即拒绝新派发，并在响应/审计里给出在途会话的 task id 与分支。
CODING_NODE_INFLIGHT_REASON = "coding_node_inflight_mutex"
_CODING_AGENT = "coding"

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
        from src.domains.mgmt.pipeline_config import get_pipeline_config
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


def claim_issue_dispatch_lease(repo_key: str, issue_number,
                               target_agent: str = "coding",
                               current_seq: int = 0) -> dict:
    """同 Issue coding 派发的原子租约（Issue #7290）。

    以 ``event_active_guard`` 的 ``(repo_key, issue_id, agent_type)`` 唯一键为租约，
    不用事件状态查询判定：抢到（或本事件已持有）即把租约绑定到 ``current_seq`` 并
    返回 ``{}``；任一在跑 coding 派发持有租约时返回其持有者，调用方让位。抢占/回读/
    陈旧回收复用既有 ``claim_stage_guard``，因此「高 seq 先跑、低 seq 补派」的乱序
    路径也能看到对方，同一 Issue 至多一条 coding 派发通过。

    返回持有者 ``{"seq", "agent", "status", "created_at", ...}``；无冲突返回 ``{}``。
    查询/抢占异常 fail-open 返回 ``{}``（不误杀正常派发）。
    """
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
            # 新抢占的守卫行初始 seq=0，绑定到本事件；已绑定当前 seq 时为 no-op。
            update_event_guard_seq(repo_key, _issue_ref, target_agent, cur)
        return {}
    except Exception as _e:  # noqa: BLE001 - 守卫故障 fail-open，不误杀正常派发
        log.warning(f"A2A guard: claim issue dispatch lease failed "
                    f"repo={repo_key} issue=#{issue_number} agent={target_agent}: {_e}")
        return {}


def find_active_duplicate(repo_key: str, issue_number, target_agent: str,
                          scene_id: str, context_key: str = "",
                          window_seconds: int | None = None,
                          include_same_context: bool = False,
                          exclude_seq: int = 0,
                          exclude_seqs: set | None = None) -> dict:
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


def _find_inflight_coding_node(repo_key: str, issue_number, exclude_seq: int = 0) -> dict:
    """同单在途编码事件查询（fail-open：查询失败返回 {}，不误杀派发）。"""
    try:
        from src.domains.runtime.event_store import find_inflight_issue_node
        return find_inflight_issue_node(
            repo_key, f"#{issue_number}", exclude_seq=exclude_seq,
            agent_type=_CODING_AGENT) or {}
    except Exception as e:  # noqa: BLE001 - 查询失败按无在途放行
        log.warning(f"A2A guard: coding in-flight query failed: {e}")
        return {}


def _coding_branch_hint(issue_number, pr_number) -> str:
    """在途编码会话的开发分支名（``feat/issue-<n>[-pr-<p>]``，失败返空）。

    分支命名复用交付侧 ``repogit._issue_branch``，避免两处各持一份命名约定。
    """
    try:
        from src.kernel.issue_ident import native_issue_number
        from src.domains.runtime.engine.repogit import _issue_branch
        num = native_issue_number(issue_number)
        if not num:
            return ""
        return _issue_branch(num, pr_number)
    except Exception:  # noqa: BLE001 - 提示分支推导失败不阻断互斥
        return ""


def _inflight_coding_hint(issue_number, inflight: dict) -> dict:
    """在途编码会话的 task id / 分支提示（best-effort，缺失留空不伪造）。"""
    seq = int((inflight or {}).get("seq") or 0)
    task_id = ""
    if seq > 0:
        try:
            from src.domains.runtime import public as runtime_public
            task_id = str(runtime_public.latest_task_id_for_event(seq) or "")
        except Exception as e:  # noqa: BLE001 - 提示读取失败不影响互斥判定
            log.debug(f"A2A guard: inflight coding task lookup failed seq={seq}: {e}")
    return {"inflight_seq": seq,
            "inflight_task_id": task_id,
            "inflight_branch": _coding_branch_hint(
                issue_number, (inflight or {}).get("pr_number") or "")}


def _inflight_coding_holder(repo_key: str, issue_number: str,
                            inflight: dict) -> dict | None:
    """在途编码事件存在 → 返回带 task id/分支提示的 cross_channel_active holder。

    无在途事件返回 None；holder 标记 ``mutex_reason``，由调用方落 ``event_skipped``
    留痕。目标为 coding 的判定由调用点在进入本函数前完成。
    """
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

    门禁复查、阶段守卫（``claim_stage_guard``）、fingerprint 台账与事件落库全部
    落在 runtime 域，原子段由 **runtime 域锁**串起——门禁查询与事件插入分属不同
    锁段会导致并发同键双落库。整段嵌套进程级 session 锁即跨锁族嵌套（Issue #6711
    锁序护栏禁止的形态），跨域读一律在锁段外预取。
    ``exclude_seq`` 透传到三次复查，确保手动补发（a2a-redo）在原子阶段仍能
    排除源事件自身（Issue #1962）。
    返回 ``(kind, value)``：

    - ``("ok", seq)``：已落库；
    - ``("duplicate_key", {...})``：时间窗内已有 completed 或同上下文活跃事件；
    - ``("active_dispatch", {...})``：短窗内已有不同上下文的活跃事件；
    - ``("duplicate_fingerprint", {...})``：Issue #4909 同 payload fingerprint
      在窗口内已派发（含并发同键只有一路落库）；
    - ``("duplicate_dispatch_key", {...})``：Issue #7179 同 ``(repo, pr, head_sha)``
      （无 head 时为事件 seq）的 a2a 诉求已在途/已终态，本请求不新建可执行事件；
    - ``("cross_channel_active", {...})``：Issue #5119 同 Issue 同阶段已有
      issue_updated/a2a 在跑事件持有阶段守卫，复用已有执行、不新建事件。
      Issue #6892：目标为 issue 节点且同单任意场景存在在途 issue 节点时同样命中
      该 kind（holding 由 ``event_skipped`` 的 ``issue_node_inflight_mutex`` 留痕）。
      Issue #7120：目标为 coding 且同单存在在途编码事件（含 queued）时同样命中
      （holding 由 ``event_skipped`` 的 ``coding_node_inflight_mutex`` 留痕，并带
      在途 task id / 分支）。

    Issue #4909：``fingerprint`` 非空时在落库前做台账原子占位
    （``UNIQUE(repo_key, fingerprint)``），成功后绑定本次事件 seq；落库失败释放
    占位，避免空占位在窗口内阻塞后续派发。

    ``skill`` 随 running 事件落 events.skill，使其与派发快照一致；缺省空串。
    """
    from src.domains.runtime.event_store import db_lock as _rt_lock
    from src.domains.runtime.event_store import _resolve_org_id_before_lock
    from src.domains.runtime.event_store import append_event
    # org 预取在锁段外：mgmt 归属读持进程级 session 锁，锁内调用即跨族嵌套（#6711）。
    _org_id_pre = _resolve_org_id_before_lock(repo_key)
    if _org_id_pre is None:
        return "", {}
    _org_id = str(_org_id_pre)
    with _rt_lock:
        # Issue #7178：同轮收敛。同源段的在途事件直接复用（不再追加）；不同源段
        # 的新一轮落新事件后取代旧在途事件，保证同 issue + 同 agent 不会并列 running。
        # 显式 queue 不取代（排队语义）。无源段 seq 时 prepare 返回空计划，交回
        # 下面的既有门禁（#1667 duplicate_a2a / queued）。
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
            # 新一轮取代旧事件期间的并发复查：待取代的旧事件会在本次取代后消失，
            # 复查时排除它们，但**不跳过** #6892 同单 issue 节点互斥与活跃去重——
            # 二者仍要挡住计划外的其它在途执行（Spec「不改派发策略」）。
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
        # 新一轮 explicit supersede 的时间窗复查会命中「刚刚终态的前序事件」而误判
        # 重复（next_hop 正是前序终态后发生），故仅在无取代计划时执行。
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
            # Issue #7120：同单编码在途互斥。排队中的编码事件不占阶段守卫，仅靠
            # claim_stage_guard 会漏掉并落成第二条编码事件。命中即拒绝新派发并在审计里
            # 留下在途会话的 task id 与分支。
            if str(target_agent or "").strip().lower() == _CODING_AGENT:
                _holder = _inflight_coding_holder(
                    repo_key, issue_number,
                    _find_inflight_coding_node(repo_key, issue_number, exclude_seq))
                if _holder:
                    record_skip(
                        repo_key, issue_number, _CODING_AGENT,
                        CODING_NODE_INFLIGHT_REASON,
                        detail=(f"target={target_agent} "
                                f"held_by_seq={_holder.get('seq', 0)} "
                                f"task_id={_holder.get('inflight_task_id', '')} "
                                f"branch={_holder.get('inflight_branch', '')} "
                                f"status={_holder.get('status', '')} "
                                f"event_type={_holder.get('event_type', '')}"))
                    return "cross_channel_active", _holder
        # Issue #5119：跨通道阶段在跑互斥。issue_updated 落库侧已抢占同一张
        # event_active_guard；a2a 通道此前无条件豁免，导致双通道可各起一个
        # runtime。这里与 issue_updated 共用 claim_stage_guard：抢不到即复用已有
        # 执行（返回 cross_channel_active + holder），不再新建事件/任务。
        _issue_ref = f"#{issue_number}" if issue_number else "#0"
        _guard_claimed = False
        # supersede 新一轮：旧事件此刻仍持有阶段守卫，先抢新守卫必然失败；改为
        # 落库成功、旧事件迁 superseded（其终态钩子释放旧守卫）后再抢新守卫。
        # 这样任何 append 前的失败路径都不会留下「running 但无守卫」的旧事件。
        if target_agent and not _supersede_seqs:
            from src.domains.runtime.event_store import claim_stage_guard
            _guard_ok, _guard_holder = claim_stage_guard(
                repo_key, _issue_ref, target_agent)
            if not _guard_ok:
                return "cross_channel_active", _guard_holder
            _guard_claimed = True
        # Issue #4909：fingerprint 台账原子占位（唯一约束兜底并发同键双落库）。
        # supersede 新一轮的 payload 与旧事件不同（源段/context 已变），旧台账占位
        # 不应阻断本轮，故该路径不占位。
        _fp_kind, _fp_info = "claimed", 0
        if fingerprint and not _supersede_seqs:
            from src.api.a2a_dispatch_idempotency import claim_dispatch_fingerprint
            _fp_kind, _fp_info = claim_dispatch_fingerprint(
                repo_key, issue_number, target_agent, fingerprint)
            if _fp_kind == "duplicate":
                if _guard_claimed:
                    from src.domains.runtime.event_store import release_event_guard
                    release_event_guard(repo_key, _issue_ref, target_agent, 0)
                return "duplicate_fingerprint", _fp_info
        # Issue #7179：业务幂等键（repo, pr, head_sha；无 head 时事件 seq）先原子
        # 占位，事件落库后再把占位绑定到真实 seq（两段提交，非同一事务）。绑定失败
        # 或两段之间崩溃时占位停在 event_seq=0，派发层按「未绑定占位」接管，不会把
        # 合法事件判成重复。
        _dk_kind = "no_key"
        _dk_ident = {"pr_number": "", "head_sha": ""}
        if dispatch_key:
            from src.domains.runtime.a2a_event_dispatch_dedupe import (
                a2a_dispatch_identity, claim_a2a_event_dispatch)
            _dk_ident = a2a_dispatch_identity(payload if isinstance(payload, dict) else {})
            _dk_kind, _dk_info = claim_a2a_event_dispatch(
                repo_key, dispatch_key,
                pr_number=_dk_ident["pr_number"],
                head_sha=_dk_ident["head_sha"],
                agent=target_agent)
            if _dk_kind == "duplicate":
                if fingerprint:
                    from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
                    release_dispatch_fingerprint(repo_key, fingerprint)
                if _guard_claimed:
                    from src.domains.runtime.event_store import release_event_guard
                    release_event_guard(repo_key, _issue_ref, target_agent, 0)
                return "duplicate_dispatch_key", _dk_info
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
                skill=skill,
                org_id=_org_id,
            )
        except Exception:
            if fingerprint:
                from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
                release_dispatch_fingerprint(repo_key, fingerprint)
            if _dk_kind == "claimed":
                from src.domains.runtime.a2a_event_dispatch_dedupe import (
                    release_a2a_event_dispatch)
                release_a2a_event_dispatch(repo_key, dispatch_key)
            if _guard_claimed:
                from src.domains.runtime.event_store import release_event_guard
                release_event_guard(repo_key, _issue_ref, target_agent, 0)
            raise
        if fingerprint and not _supersede_seqs and int(seq or 0) > 0:
            from src.api.a2a_dispatch_idempotency import bind_dispatch_fingerprint
            bind_dispatch_fingerprint(repo_key, fingerprint, seq, status=status)
        elif fingerprint and not _supersede_seqs and int(seq or 0) <= 0:
            from src.api.a2a_dispatch_idempotency import release_dispatch_fingerprint
            release_dispatch_fingerprint(repo_key, fingerprint)
        # Issue #7179：把业务幂等键绑定到真实事件 seq；绑定失败释放占位，让派发层
        # 下次以未绑定占位接管，而不是把合法事件判重复。
        if _dk_kind == "claimed":
            from src.domains.runtime.a2a_event_dispatch_dedupe import (
                bind_a2a_event_dispatch, release_a2a_event_dispatch)
            if int(seq or 0) > 0:
                _bound = bind_a2a_event_dispatch(
                    repo_key, dispatch_key, int(seq), status="registered",
                    pr_number=_dk_ident["pr_number"],
                    head_sha=_dk_ident["head_sha"], agent=target_agent)
                if not _bound:
                    release_a2a_event_dispatch(repo_key, dispatch_key)
            else:
                release_a2a_event_dispatch(repo_key, dispatch_key)
        if _guard_claimed:
            from src.domains.runtime.event_store import update_event_guard_seq, release_event_guard
            if int(seq or 0) > 0:
                update_event_guard_seq(repo_key, _issue_ref, target_agent, int(seq))
            else:
                release_event_guard(repo_key, _issue_ref, target_agent, 0)
        if _supersede_seqs:
            # Issue #7178：新事件已落库，旧在途事件迁 superseded（其终态钩子释放
            # 旧守卫）并回填取代关系；只有迁移成功的旧事件才写 superseded_by_seq。
            from src.domains.runtime.event_store import supersede_a2a_round
            _new_seq = int(seq or 0)
            if _new_seq < 0:
                _new_seq = -_new_seq
            _done = supersede_a2a_round(
                _supersede_seqs, _new_seq, reason="same_issue_agent_new_round")
            if isinstance(payload, dict) and _done:
                payload["superseded_old"] = list(_done)
            if target_agent and _new_seq > 0:
                from src.domains.runtime.event_store import (
                    claim_stage_guard, update_event_guard_seq)
                # 旧事件已在上面迁 superseded 并释放守卫；抢到即绑定新 seq。
                # 抢不到说明另有在途持有者（已由上面的复查放行判定），不误删其守卫。
                _guard_ok, _ = claim_stage_guard(repo_key, _issue_ref, target_agent)
                if _guard_ok:
                    update_event_guard_seq(repo_key, _issue_ref, target_agent, _new_seq)
            log.info(f"A2A #7178: new round seq={seq} superseded old={_done} "
                     f"issue=#{issue_number} agent={target_agent}")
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
        from src.domains.runtime.event_store import append_skipped_event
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

