"""流水线节点状态统一计算模块。

以菜单流水线页的"事件状态法"为基准，任务详情页对齐到同一套逻辑。
新增 cancelled(4) 和 skipped(5) 状态码。

Issue #539：pipeline 汇总新增「需求级业务状态」（review_status）与
阶段「任务/结果引用」（segments[].output.task_ref / result_ref），
与既有「事件执行状态」（顶层 status = 事件执行结束）明确区分。
"""

import json as _json
import logging
import re
from datetime import datetime, timezone

from src.kernel.db_registry import DomainUnavailable

from src.api.pipeline_constants import (
    DEFAULT_CONFIRM_MINUTES,
    PAUSED_ISSUE_STATUSES,
    PIPELINE_SEGMENT_EVENT_TYPES,
    TERMINAL_ISSUE_STAGES,
    TERMINAL_TASK_STATUSES,
)

log = logging.getLogger(__name__)

# 状态码（与菜单流水线页现有 0/1/2/3 兼容，新增 4/5）
STATUS_PENDING = 0
STATUS_RUNNING = 1
STATUS_COMPLETED = 2
STATUS_FAILED = 3
STATUS_CANCELLED = 4    # 新增
STATUS_SKIPPED = 5      # 新增

# event status → node status 映射
EVENT_STATUS_MAP = {
    "pending": STATUS_PENDING,
    "running": STATUS_RUNNING,
    "completed": STATUS_COMPLETED,
    "failed": STATUS_FAILED,
    "cancelled": STATUS_CANCELLED,
    # Issue #3444：评论内容去重留痕事件（不派发任务）显式标为 skipped，
    # 避免未知状态按 pending 渲染成「待执行」。
    "skipped": STATUS_SKIPPED,
    "deduped": STATUS_SKIPPED,
    # 接管中：原 worker 已被 cancel，Issue 由本地交互式会话来推进。
    # 展示上等同「进行中」，但服务端不写 running —— runner 已退出，
    # 声称 running 会误导 claim / 串行槽 / 超时判断。
    "takeover": STATUS_RUNNING,
}

# 流水线终态阶段
DONE_STAGES = ("done", "pending_review")

# Issue #3444：评论内容去重留痕事件的状态集（与 event_store 的
# find_recent_duplicate_comment「真实处理事件」口径一致）。events 表中
# status='skipped'/'deduped' 的行均为去重/跳过留痕（不派发任务），
# 携带真实 agent_type 仅供审计定位。
DEDUP_LEFTOVER_STATUSES = ("skipped", "deduped")

# 系统留痕事件（重派 / 停滞 / 阻塞）的唯一口径在 `src.kernel.system_trace_events`：
# 它们不是执行载体，不能当作节点「最新事件」参与状态聚合，否则一条重派记录会把
# 原节点的真实状态覆盖掉；也不能作为重派/A2A 的目标。
from src.kernel.system_trace_events import (  # noqa: E402  (常量集中区，放在业务函数前)
    SYSTEM_TRACE_EVENT_TYPES,
    TRACE_ACTOR,
    TRACE_KIND_BY_EVENT_TYPE,
    TRACE_SOURCE,
    is_system_trace_event,
)

__all__ = [
    "SYSTEM_TRACE_EVENT_TYPES",
    "TRACE_ACTOR",
    "TRACE_KIND_BY_EVENT_TYPE",
    "TRACE_SOURCE",
    "is_system_trace_event",
    "attach_trace_origins",
    "attach_trace_origins_for",
    "trace_origin_resolver",
]


def _payload_dict(pl) -> dict:
    """把 payload（dict 或 JSON 文本）规整成 dict；解析不了返回 {}。"""
    if isinstance(pl, str):
        try:
            pl = _json.loads(pl) if pl.strip() else {}
        except (TypeError, ValueError):
            return {}
    return pl if isinstance(pl, dict) else {}


def _trace_payload_of(e, extra: dict, seq) -> dict:
    """留痕行的 payload 视图：行内有 dict 就用行内的，否则用补查结果。

    补查结果只参与归属解析，**不回写响应行**——`payload` 是对外投影
    （payload_view 仅 files/guard_impact），写回原始列值会改变响应契约
    （QA #5402 第三轮 F-1）。
    """
    inline = _payload_dict(e.get("payload"))
    raw = _payload_dict(extra.get(seq))
    if not raw:
        return inline
    # 行内的 payload 是对外投影（只有 files/guard_impact），补查结果才带归属字段；
    # 合并供解析用，冲突时以行内为准（投影已脱敏）。
    merged = dict(raw)
    merged.update(inline)
    return merged


def _origin_from_payload(pl: dict) -> int:
    try:
        origin = int(pl.get("event_seq") or 0)
        if not origin and str(pl.get("receipt_kind") or "").strip():
            origin = int(pl.get("failed_event_seq") or 0)
        return origin
    except (TypeError, ValueError):
        return 0


def _trace_origin_seq(e, extra=None) -> int:
    """从留痕事件 payload 里取它指向的原事件 seq；取不到返回 0。"""
    if not isinstance(e, dict):
        return 0
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    # `failed_event_seq` 只对回执（带 receipt_kind）指向原执行；处置留痕同样带这个
    # 字段，但它本身是时间线上的独立一行，跟随它会与失败行合并。
    return _origin_from_payload(pl)


def _trace_receipt_kind(e, extra=None) -> str:
    """回执行 payload 里的业务结论（failed / unconsumed_hold 等）；非回执返回空串。"""
    if not isinstance(e, dict):
        return ""
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    return str(pl.get("receipt_kind") or "").strip()


def _trace_task_id(e, extra=None) -> str:
    """从留痕事件 payload 里取它指向的任务 id；取不到返回空串。

    写入侧契约不一致（QA #5402 第二轮 CS8-05）：`runtime_retry` 的 payload 带
    `event_seq`，而 `runtime_stalled` / `runtime_blocked` 只带 `task_id`
    （stall_observe.record_observability_timeline 三种 payload 形态）。
    因此除 event_seq 外还必须能按 task_id 反查原事件。
    """
    if not isinstance(e, dict):
        return ""
    pl = _trace_payload_of(e, extra or {}, e.get("seq"))
    return str(pl.get("task_id") or "")


def _mark_trace_rows(traces) -> None:
    """给留痕行打上 `is_trace` / `trace_kind`（前端只消费这两个字段）。"""
    for e in traces:
        e["is_trace"] = True
        e["trace_kind"] = TRACE_KIND_BY_EVENT_TYPE.get(
            str(e.get("event_type") or ""), "blocked")


def trace_origin_resolver(db, db_lock, reader=None):
    """构造 `seq -> {origin, receipt_kind}` 的批量解析器（**一次** db_lock 内完成两步查询）。

    留痕行的 payload 既不在响应投影里（payload_view 只回 files/guard_impact），
    写入形态还不一致：`runtime_retry` 带 event_seq，`stalled`/`blocked` 只带
    task_id，失败/挂起回执用 failed_event_seq 指向原执行并携带 receipt_kind。
    因此在同一把锁里先取 payload 列，再按 task_id 批量反查
    `agent_tasks.event_seq`，避免请求路径上抢两次进程级全局锁（QA #5402 CS7-02）。
    """
    def _resolve_with_cursor(c, seqs):
        c.execute(
            "SELECT seq, payload FROM events WHERE seq IN ({})".format(
                ",".join("?" * len(seqs))),
            tuple(seqs))
        payloads = {int(r[0]): r[1] for r in c.fetchall()}
        meta, task_ids = {}, {}
        for seq, rp in payloads.items():
            pl = _payload_dict(rp)
            receipt_kind = str(pl.get("receipt_kind") or "")
            origin = _origin_from_payload(pl)
            meta[seq] = {"origin": origin, "receipt_kind": receipt_kind}
            if origin:
                continue
            tid = str(pl.get("task_id") or "")
            if tid:
                task_ids[seq] = tid
        if task_ids:
            ids = sorted(set(task_ids.values()))
            c.execute(
                "SELECT id, event_seq FROM agent_tasks WHERE id IN ({})".format(
                    ",".join("?" * len(ids))),
                tuple(ids))
            by_task = {str(r[0]): int(r[1]) for r in c.fetchall()
                       if r[1] is not None}
            for seq, tid in task_ids.items():
                if by_task.get(tid):
                    meta[seq]["origin"] = by_task[tid]
        return meta

    def _resolve(seqs):
        if not seqs:
            return {}
        if reader is not None:
            with reader() as c:
                return _resolve_with_cursor(c, seqs)
        with db_lock:
            c = db.cursor()
            try:
                return _resolve_with_cursor(c, seqs)
            finally:
                c.close()
    return _resolve


def _origin_meta(item):
    """把 loader 结果规整成 (origin, receipt_kind)，兼容旧的 `{seq: origin}` 形态。"""
    if isinstance(item, dict):
        try:
            origin = int(item.get("origin") or 0)
        except (TypeError, ValueError):
            origin = 0
        return origin, str(item.get("receipt_kind") or "").strip()
    try:
        return int(item or 0), ""
    except (TypeError, ValueError):
        return 0, ""


def _resolve_origins(traces, extra, origin_loader):
    """返回 (origin 映射, receipt_kind 映射)：行内 payload 优先，否则批量补查一次。"""
    resolved, receipt_kinds, missing = {}, {}, []
    for e in traces:
        origin = _trace_origin_seq(e, extra)
        if origin:
            resolved[id(e)] = origin
        else:
            missing.append(e)
        kind = _trace_receipt_kind(e, extra)
        if kind:
            receipt_kinds[id(e)] = kind
    if missing and origin_loader is not None:
        try:
            extra_meta = origin_loader([int(e["seq"]) for e in missing
                                        if e.get("seq") is not None]) or {}
        except (TypeError, ValueError, KeyError) as exc:
            log.debug(f"trace origins: lookup degraded: {exc!r}")
            extra_meta = {}
        except DomainUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - 展示增强，DB 故障不得影响主查询
            log.warning(f"trace origins: lookup failed: {exc!r}")
            extra_meta = {}
        for e in missing:
            origin, kind = _origin_meta(extra_meta.get(int(e.get("seq") or 0)))
            if origin:
                resolved[id(e)] = origin
            if kind:
                receipt_kinds[id(e)] = kind
    return resolved, receipt_kinds


def _aggregate_trace_marks(traces, resolved, by_seq) -> None:
    """把每类留痕按原事件聚合成 `trace_marks`，并给原事件行补 `retry_count`。

    回执只表示原执行已终结，不是一次「重派/停滞/阻塞」留痕，因此只回填
    origin_event_seq 供前端跳转，不并入原事件行的 trace_marks 徽标。
    """
    marks = {}
    for e in traces:
        origin = resolved.get(id(e))
        if not origin:
            continue
        e["origin_event_seq"] = origin
        if e.get("receipt_kind"):
            continue
        kind = str(e.get("trace_kind") or "")
        bucket = marks.setdefault(origin, {})
        bucket[kind] = bucket.get(kind, 0) + 1
    for origin, counts in marks.items():
        target = by_seq.get(origin)
        if target is None:
            # 原事件不在本次窗口内：只留 origin_event_seq，由前端降级成紧凑行。
            continue
        target["trace_marks"] = counts
        if counts.get("retry"):
            target["retry_count"] = counts["retry"]


def attach_trace_origins(events, origin_loader=None) -> None:
    """回填系统留痕事件的原事件归属，并给留痕行打上 `is_trace` / `trace_kind`。

    只写展示字段（`is_trace` / `trace_kind` / `receipt_kind` / `origin_event_seq` /
    `trace_marks` / `retry_count`），**绝不改写 `events[].payload`**：那是对外投影，退回原始列文本
    会让 dict 消费者（CLI `grape issues pipeline detail`、脚本、旧前端 chunk）
    在留痕行上炸 `'str' object has no attribute 'get'`（QA #5402 F-1）。

    `origin_loader(seqs)` 负责在库里解析仍在窗口外的归属与 `receipt_kind`
    （见 trace_origin_resolver）；普通读取失败降级（留痕行保留无 origin 形态），
    三库缺 DSN 的 `DomainUnavailable` 显式上抛。
    """
    if not events:
        return
    by_seq = {}
    for e in events:
        if not isinstance(e, dict) or e.get("seq") is None:
            continue
        try:
            by_seq[int(e["seq"])] = e
        except (TypeError, ValueError):
            continue  # 非数字 seq 的行不参与归属解析（绝不抛，见函数契约）
    traces = [e for e in by_seq.values() if is_system_trace_event(e)]
    if not traces:
        return
    _mark_trace_rows(traces)
    resolved, receipt_kinds = _resolve_origins(traces, {}, origin_loader)
    for e in traces:
        kind = receipt_kinds.get(id(e))
        if kind:
            e["receipt_kind"] = kind
    _aggregate_trace_marks(traces, resolved, by_seq)


def attach_trace_origins_for(db, db_lock, events, reader=None) -> None:
    """仓库流水线 / 需求详情 / 事件详情 / Agent 事件列表等读路径的唯一装配入口。

    路由只需一行：解析器与锁都由这里决定，新增读路径不必再抄一遍 loader 构造。
    ``reader`` 非空时走免锁读通道（调用方传入 ``runtime_read`` 上下文工厂）。
    """
    attach_trace_origins(
        events, origin_loader=trace_origin_resolver(db, db_lock, reader=reader))


def is_dedup_leftover_event(e) -> bool:
    """Issue #3444：判断事件是否为去重/跳过留痕（不参与节点状态聚合）。

    events 表中 status='skipped'/'deduped' 的行均为去重留痕
    （append_comment_dedup_event 写入，payload 带 `_dedup.deduped=True`），
    不派发任务、不代表节点执行进度；聚合「最新事件」时必须排除，否则重复评论
    到达后会把仍在 running / 已 completed 的真实节点状态覆盖成 skipped/pending。
    口径与 event_store.find_recent_duplicate_comment 的
    `status NOT IN ('skipped','deduped')`（真实处理事件）一致。

    按 status 单条件判定即可：append_comment_dedup_event 是 events.status='skipped'
    的唯一写入者（event_pipeline 提前 return 的 skipped 走 event_skipped 审计表，
    不落 events 行）；`deduped` 为预留别名（当前无写入者），保留在状态集内与判重
    查询口径对齐。SQL 侧（_issue_latest_event_status_by_agent）也按状态列过滤，
    不解析 payload，保证两处判定一致。
    """
    return isinstance(e, dict) and str(e.get("status") or "") in DEDUP_LEFTOVER_STATUSES


def extract_failed_node(nodes, statuses=None):
    """提取首个失败节点 (failed_node, failed_node_name)——路线图统一口径（Issue #2432）。

    nodes 可来自 compute_node_statuses（自带 node_status），也可配合 statuses 列表使用；
    多失败节点只取第一个，节点级 failed_node_name 优先，回退节点 name。
    """
    for i, node in enumerate(nodes or []):
        if statuses is not None:
            status = statuses[i] if i < len(statuses) else None
        else:
            status = node.get("node_status")
        if status != STATUS_FAILED:
            continue
        failed_node = node.get("failed_node") or node.get("id", "") or node.get("tag", "")
        failed_node_name = node.get("failed_node_name") or node.get("name") or failed_node
        return failed_node, failed_node_name
    return "", ""


def compute_node_statuses(nodes, issue_events, current_stage,
                          repo_key="", issue_id=""):
    """统一计算流水线节点状态。

    参数：
        nodes: 节点列表（来自场景配置或 AGENT_ORDER 兜底）
        issue_events: 该 Issue 的事件列表（按 seq ASC）
        current_stage: issue_state.stage
        repo_key / issue_id: 提供时查询 active 接管，命中节点锁定 running（Issue #3201）

    返回：(nodes, statuses)
        nodes: 带 node_status 和 latest_event 的节点列表
        statuses: 状态码列表
    """
    # 深拷贝 nodes 避免修改原始配置
    nodes = [dict(n) for n in nodes]
    is_done = current_stage in DONE_STAGES

    # Issue #3201：active 接管期间该节点状态固定 running，不被后续 completed 覆盖。
    takeover_agent = ""
    if repo_key and issue_id:
        try:
            from src.domains.runtime.engine.takeover import active_takeover_for
            # 只读形态：流水线列表/详情是 GET 读路径，不能在这里落库自愈
            # （N 个 issue = N 次写库 + N+1 查询，见 PR #1869 架构审查 M1）。
            _tko = active_takeover_for(repo_key, issue_id, readonly=True)
            if _tko:
                takeover_agent = str(_tko.get("agent_type") or "")
        except Exception as e:
            log.warning(f"compute_node_statuses: takeover lookup failed: {e}")

    # 按 agent_type 分组，保留最新一条事件（后覆盖前；先按 seq 升序排序，不依赖调用方传入顺序）
    # Issue #3201：skipped_takeover 是「被守门忽略」的事件，不参与最后一条事件映射。
    # Issue #3444：评论内容去重留痕（is_dedup_leftover_event）不参与——它是审计
    # 留痕而非节点执行记录，若成为「最新事件」会把仍在 running / 已 completed 的
    # 真实事件覆盖成 skipped/pending。
    events_by_agent = {}
    for e in sorted(issue_events, key=lambda x: x.get("seq") or 0):
        at = e.get("agent_type", "")
        if (at and str(e.get("status") or "") != "skipped_takeover"
                and not is_dedup_leftover_event(e)
                # 系统留痕（重派/停滞/阻塞记录）不是执行载体：混进来会把原节点
                # 的真实状态覆盖成「已完成/失败」，与「没有引擎执行」是同一类误读。
                and not is_system_trace_event(e)):
            events_by_agent[at] = e

    statuses = []
    for n in nodes:
        nid = n.get("id", "")
        latest_event = events_by_agent.get(nid)
        # Issue #2268：组织场景节点 id 是 org_vod/org_intake/org_dispatch/org_aggregate，
        # 但事件 agent_type 记录的是节点 tag（vod/issue/coding/qa）。只按 id 匹配时
        # 组织流水线四个节点永远查不到事件 → 全部灰色「待处理」。
        if not latest_event:
            _tag = str(n.get("tag") or "").strip()
            if _tag and _tag != nid:
                latest_event = events_by_agent.get(_tag)

        if latest_event:
            # 有事件：按最新 event 状态映射
            evt_status = latest_event.get("status", "pending")
            status = EVENT_STATUS_MAP.get(evt_status, STATUS_PENDING)

            # done 阶段：cancelled 视为 completed
            if is_done and status == STATUS_CANCELLED:
                status = STATUS_COMPLETED
        else:
            # 无事件
            if is_done:
                status = STATUS_SKIPPED  # 流水线已结束但该节点未执行
            else:
                status = STATUS_PENDING

        if takeover_agent and nid == takeover_agent:
            status = STATUS_RUNNING
            n["takeover"] = True

        n["node_status"] = status
        n["latest_event"] = latest_event
        # Issue #2432：失败节点输出失败节点名（不输出失败原因）。
        # failed_node 为终态落库字段；老数据/未迁移库回退按事件 agent_type 推断。
        if status == STATUS_FAILED:
            _fn = (latest_event or {}).get("failed_node") or nid
            n["failed_node"] = _fn
            n["failed_node_name"] = n.get("name") or _fn
        else:
            n["failed_node"] = ""
            n["failed_node_name"] = ""
        statuses.append(status)

    return nodes, statuses


# ===================== Issue #2050：停滞态（stalled）可见性 =====================

STALL_STATE_RUNNING = "running"
STALL_STATE_COMPLETED = "completed"
STALL_STATE_PAUSED = "paused"
STALL_STATE_GRACE = "grace"
STALL_STATE_STALLED = "stalled"
STALL_STATE_UNKNOWN = "unknown"

# Issue #5361：Issue 原生终态词汇单源 = a2a closed 门禁（closed 及平台变体），
# 不再在此保留第二份字面量，避免两处终态集合未来漂移（QA 判断项 S1）。
from src.api.a2a_dispatch_idempotency import (
    CLOSED_ISSUE_STATES as TERMINAL_ISSUE_STATES,
    is_issue_closed_state,
)


def is_issue_terminal(*, stage="", task_status="", issue_state="") -> bool:
    """Issue #5361 统一终态判定（停滞终态前置门的单一判据）。

    命中任一即视为「需求已收口，不应再报停滞」：
    - Issue 原生 state 已 closed/cancelled 等终态（VCS 权威，归一逻辑复用
      ``is_issue_closed_state``，兼容 dict 形态）；
    - 内部 ``stage`` 已落 TERMINAL_ISSUE_STAGES（done/pending_review/cancelled）；
    - 内部 ``task_status`` 已落 TERMINAL_TASK_STATUSES。
    ``pending_review`` 属人工闸门，同样不再报 stalled。

    注意：仅「pipeline 最新事件 completed」不等于 Issue 终态——那正是
    Issue #4902 的 stage_not_advanced 场景（执行完成但需求仍在途），不得短路。
    """
    if is_issue_closed_state(issue_state):
        return True
    return (str(stage or "").strip() in TERMINAL_ISSUE_STAGES
            or str(task_status or "").strip() in TERMINAL_TASK_STATUSES)


def resolve_stall_verdict(verdict, *, terminal=False):
    """Issue #5361 统一停滞判定入口的终态前置门。

    ``observability.stall`` 经本函数收口；顶层停滞字段在 ``compute_stall_state``
    内用同一 ``is_issue_terminal`` 判据短路。终态时强制 ``stalled=False``、
    ``stall_state`` 不为 ``stalled``；其余字段（含 ``stalled_minutes``）原值保留，
    读侧字段契约不变。
    """
    if not isinstance(verdict, dict) or not terminal:
        return verdict
    verdict["stalled"] = False
    if str(verdict.get("stall_state") or "") == STALL_STATE_STALLED:
        verdict["stall_state"] = STALL_STATE_COMPLETED
    return verdict


def _pipeline_segments(issue_events):
    """取流水线段事件（排除 admin_action / assignee_changed 等非段事件）。

    当事件行带 ``event_type`` 时只认 a2a_event（真实的 agent 执行段）；
    历史 archive 段没有 event_type 字段时按全量段兼容（无法区分类型）。
    """
    typed = [e for e in issue_events if str(e.get("event_type") or "").strip()]
    if typed:
        # PIPELINE_SEGMENT_EVENT_TYPES 与 NON_PIPELINE_EVENT_TYPES 互斥（前者只有
        # a2a_event，后者是 admin_action/assignee_changed），旧写法里的排除子句恒真，
        # 已删（QA 第 5 轮 M3）。存在 typed 行时整体忽略无类型行：无类型行来自
        # archive 快照，同一 issue 同时出现两套时以 DB 的 typed 行为准，避免重复计段。
        return [e for e in typed
                if str(e.get("event_type") or "").strip() in PIPELINE_SEGMENT_EVENT_TYPES]
    return list(issue_events)


def _parse_stall_ts(value):
    """解析事件时间（统一复用巡检的时间规范：UTC aware ISO / MySQL CST）。"""
    if not value:
        return None
    try:
        from src.api.patrol import _parse_dt
        return _parse_dt(str(value))
    except Exception:
        return None


def compute_stall_state(issue_events, stage, task_status="", confirm_minutes=None,
                        issue_state=""):
    """判定流水线是否「完成但未接力（stalled）」并给出停滞时长（分钟）。

    判据与巡检兜底一致：末个流水线段（a2a_event）completed、issue 未到终态，
    且距末段 ``completed_at`` 已超过确认窗（默认 patrol:confirm_minutes）。
    admin_action / assignee_changed 等审计事件不参与末段判定；存在 running 段
    时视为正常在途（running）。「等用户」暂停态（awaiting_input 等
    PAUSED_ISSUE_STATUSES）既非停滞也非完成，返回 paused，不得上板为 stalled。
    缺少 completed_at 时不回退 created_at（后者含任务运行时长，会高估停滞时长）
    ——数据异常返回 unknown。返回新增可选字段（旧字段语义不变）：
    ``stall_state`` / ``stalled`` / ``stalled_minutes``。

    Issue #5361：末尾经统一终态前置门 ``resolve_stall_verdict`` 收口——Issue
    原生 state 已 closed/cancelled 时强制非 stalled（``stalled_minutes`` 仍保留
    原算值，读侧契约不变），与 ``observability.stall`` 同源。
    """
    stage = (stage or "").strip()
    task_status = (task_status or "").strip()
    out = {"stall_state": STALL_STATE_UNKNOWN, "stalled": False, "stalled_minutes": 0}
    events = [e for e in (issue_events or []) if isinstance(e, dict)]
    if task_status in PAUSED_ISSUE_STATUSES:
        out["stall_state"] = STALL_STATE_PAUSED
        return out
    if not events:
        return out
    events.sort(key=lambda e: e.get("seq") or 0)
    segments = _pipeline_segments(events)
    if not segments:
        return out
    last = segments[-1]
    last_status = str(last.get("status") or "").strip()
    if last_status in ("running", "dispatched", "queued", "pending"):
        out["stall_state"] = STALL_STATE_RUNNING
        return out
    # Issue #5361：终态判定只做一次（含 Issue 原生 state），全函数复用同一结果，
    # 避免同输入多处判定漂移（QA 判断项 S3）。终态仍保留 stalled_minutes 原算值。
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    if last_status != "completed":
        out["stall_state"] = (STALL_STATE_COMPLETED if terminal
                              else STALL_STATE_UNKNOWN)
        return out
    ts = _parse_stall_ts(last.get("completed_at") or "")
    if ts is None:
        if terminal:
            out["stall_state"] = STALL_STATE_COMPLETED
        return out
    minutes = max(0, int((datetime.now(timezone.utc) - ts).total_seconds() // 60))
    if confirm_minutes is None:
        try:
            from src.api.patrol import patrol_runtime_config
            confirm_minutes = patrol_runtime_config().get(
                "confirm_minutes", DEFAULT_CONFIRM_MINUTES)
        except Exception:
            confirm_minutes = DEFAULT_CONFIRM_MINUTES
    try:
        confirm_minutes = int(confirm_minutes)
    except (TypeError, ValueError):
        confirm_minutes = DEFAULT_CONFIRM_MINUTES
    out["stalled_minutes"] = minutes
    if terminal:
        out["stall_state"] = STALL_STATE_COMPLETED
        return out
    if minutes >= max(confirm_minutes, 0):
        out["stall_state"] = STALL_STATE_STALLED
        out["stalled"] = True
    else:
        out["stall_state"] = STALL_STATE_GRACE
    # 非终态才走到这里；终态已用同一 terminal 结果短路，无需二次判定。
    return out


def attach_stall_state(target, issue_events, stage, task_status="", confirm_minutes=None,
                       issue_state=""):
    """把停滞态字段叠加到 pipeline/详情响应对象（dict 或无操作）。"""
    if not isinstance(target, dict):
        return target
    target.update(compute_stall_state(issue_events, stage, task_status, confirm_minutes,
                                      issue_state=issue_state))
    return target


# ===================== Issue #539：需求级业务状态 + 阶段任务/结果引用 =====================
# 语义澄清：pipeline 顶层 `status` 仅表示「事件执行结束」（阶段执行语义，
# 如 completed = 最后一个事件执行完毕），不代表需求已确认或生产发布完成。
# 需求级业务状态由新增可选字段 `review_status`（+ `issue_stage` / `issue_task_status`）
# 独立暴露；SRE 等阶段的真实执行结论经 `segments[].output.task_ref` / `result_ref`
# 引用+摘要呈现（不内嵌全量 result_text，避免泄漏受限日志/凭据）。

# review_status 枚举（需求级业务状态）
REVIEW_STATUS_PENDING_REVIEW = "pending_review"   # 待人工确认（≠ 阶段执行完成）
REVIEW_STATUS_COMPLETED = "completed"             # 需求已完成（含生产发布完成）
REVIEW_STATUS_CANCELLED = "cancelled"             # 需求已取消
REVIEW_STATUS_AWAITING_INPUT = "awaiting_input"   # 等待用户澄清
REVIEW_STATUS_IN_PROGRESS = "in_progress"         # 流水线执行中（生产尚未开始/被打回）
REVIEW_STATUS_BLOCKED = "blocked"                 # Issue #4412：阻塞终态（401/403/缺配置等）
REVIEW_STATUS_UNKNOWN = "unknown"                 # 无法判定（显式标注，不用空值）

# result_ref.status 枚举（阶段任务结果引用状态）
RESULT_REF_AVAILABLE = "available"     # 有可读结论（附脱敏摘要）
RESULT_REF_PENDING = "pending"         # 任务在途（queued/dispatched/running），尚无结果
RESULT_REF_UNAVAILABLE = "unavailable"  # 无关联任务 / 无结果或结果不可读

_TASK_RUNNING_STATUSES = ("queued", "dispatched", "running")
_RESULT_SUMMARY_LIMIT = 240

# 凭据/token 类敏感模式（摘要前强制脱敏；复用 event_archive _redact 同思路）
_SENSITIVE_TOKEN_RES = (
    re.compile(r"(?:tk_|grape_|rta_|gh[pousr]_|AK|SK)[A-Za-z0-9_\-]{10,}"),
)
_UNAVAILABLE_TASK_REF = {"task_id": None, "task_status": "unavailable", "query_path": ""}
_UNAVAILABLE_RESULT_REF = {"status": RESULT_REF_UNAVAILABLE}


def derive_review_status(stage, task_status):
    """由需求级 stage（issue/issue_state.stage）与 task_status（issue.status）
    推导需求级业务状态。规则（优先级从高到低）：

    Issue #1599（审核态漂移收敛，方案 A）：**以 task_status 为唯一事实源**判定
    pending_review，`stage=pending_review` 不再单独判待审核——避免 resume 后
    status=processing 而 stage 残留 pending_review 时页面仍显示「待审核」。

    1. task_status=pending_review → 待人工确认；
    2. task_status=cancelled → 已取消；task_status=blocked → 阻塞终态；
    3. task_status=completed 或 stage=done → 需求已完成（含生产发布完成）；
    4. task_status=awaiting_input → 等待用户澄清；
    5. 其余在途（active/processing 或任一非空 stage）→ 流水线执行中；
    6. 两者为空 → unknown（显式标注）。
    """
    stage = (stage or "").strip()
    task_status = (task_status or "").strip()
    if task_status == "pending_review":
        return REVIEW_STATUS_PENDING_REVIEW
    if task_status == "cancelled":
        return REVIEW_STATUS_CANCELLED
    if task_status == "blocked":
        return REVIEW_STATUS_BLOCKED
    if task_status == "completed" or stage == "done":
        return REVIEW_STATUS_COMPLETED
    if task_status == "awaiting_input":
        return REVIEW_STATUS_AWAITING_INPUT
    if task_status in ("active", "processing") or stage:
        return REVIEW_STATUS_IN_PROGRESS
    return REVIEW_STATUS_UNKNOWN


def redact_sensitive(text):
    """摘要脱敏：token/AK-SK 类模式替换为 [REDACTED]（Issue #539：不泄漏凭据）。"""
    if not text:
        return ""
    out = str(text)
    for rx in _SENSITIVE_TOKEN_RES:
        out = rx.sub(lambda m: m.group(0)[:3] + "[REDACTED]", out)
    return out


def extract_result_summary(result_text, limit=_RESULT_SUMMARY_LIMIT):
    """从任务 result_text 提取可外露的结论摘要。

    result_text 可能是结构化 JSON（tasks complete 组装：conclusion/
    issue_summary/...），优先取 conclusion → issue_summary → result_text
    字段；否则按原文截断。脱敏 + 压缩空白 + 限长。空/不可解析 → ""。
    结果前导的降级标注行（``[degraded] ...``）在结构化解析前剥离，
    并在摘要开头保留，确保降级原因与受影响步骤始终可见。
    """
    if not result_text:
        return ""
    raw = str(result_text).strip()
    if not raw:
        return ""
    degrade_prefix = ""
    if raw.startswith("[degraded]"):
        head, _sep, rest = raw.partition("\n")
        degrade_prefix = head.strip()
        raw = rest.strip()
    if not raw:
        picked = degrade_prefix
    else:
        picked = raw
        try:
            obj = _json.loads(raw)
            if isinstance(obj, dict):
                for k in ("conclusion", "issue_summary", "result_text"):
                    v = obj.get(k)
                    if isinstance(v, str) and v.strip():
                        picked = v.strip()
                        break
        except Exception:
            pass
    picked = redact_sensitive(picked)
    picked = re.sub(r"\s+", " ", picked).strip()
    if degrade_prefix and degrade_prefix not in picked:
        picked = f"{degrade_prefix} {picked}".strip()
    if len(picked) > limit:
        picked = picked[:limit] + "..."
    return picked


def build_task_ref(task_id, task_status, exit_code=None, errors=None, result_text=""):
    """构造可授权查询的任务引用（task_ref）。

    Issue #4902：附带终态三元组（finish_reason/terminal/stalled），让调用方
    无需再轮询业务步骤即可判断任务是否真正完成。
    """
    from src.domains.runtime.public import terminal_fields
    ref = {
        "task_id": task_id,
        "task_status": task_status or "",
        "query_path": f"/api/runtime/tasks/{task_id}/status",
    }
    ref.update(terminal_fields(status=task_status, exit_code=exit_code,
                               errors=errors, result=result_text))
    return ref


def build_result_ref(task_status, result_text, exit_code=None, errors=None):
    """构造阶段结果引用（result_ref）：显式枚举，不用空值。

    - 任务在途 → pending；
    - 有可读结论 → available + 脱敏摘要；
    - 无关联任务 / 无结果或不可读 → unavailable。

    Issue #4902：result_ref 同时透出 finish_reason/terminal/stalled；
    completed 但非零退出、超时、权限阻断、无进展不再被当作成功结果。
    """
    from src.domains.runtime.public import terminal_fields
    terms = terminal_fields(status=task_status, exit_code=exit_code,
                            errors=errors, result=result_text)
    if (task_status or "") in _TASK_RUNNING_STATUSES:
        return {"status": RESULT_REF_PENDING, **terms}
    summary = extract_result_summary(result_text)
    if not summary:
        return {**dict(_UNAVAILABLE_RESULT_REF), **terms}
    return {"status": RESULT_REF_AVAILABLE, "summary": summary, **terms}


def load_issue_business_status(repo_keys, number):
    """读需求级 (stage, task_status)：issue 单表权威，issue_state 兜底。

    与 issues._issue_stage_map / _task_status_map 同口径（Issue #539 数据源）。
    """
    stage, task_status = "", ""
    if not repo_keys:
        return stage, task_status
    # P4：issue / issue_state 归 runtime 域 —— 读语句在该域 public，本模块不再持 SQL
    from src.domains.runtime import public as _rt_public
    try:
        stage, task_status = _rt_public.issue_business_stage_status_any(repo_keys, str(number))
        if not stage:
            stage = _rt_public.issue_state_stage_any(repo_keys, f"#{number}") or ""
    except Exception as exc:  # noqa: BLE001 - 流水线展示不允许因业务状态查询失败而中断
        log.debug(f"load_issue_business_status: business status unavailable: {exc}")
    return stage, task_status


def load_segment_task_refs(repo_keys, seqs=None):
    """按 event_seq 聚合 agent_tasks 的 (task_ref, result_ref)。

    同一 seq 多任务时保留最后创建的一条（ORDER BY created_at/id ASC 后覆盖）。
    seqs 给定时仅取这些事件的任务（避免整仓拉取 result_text 大字段）。
    查询失败 → 空映射（调用方按 unavailable 显式标注，不阻塞 pipeline）。

    Issue #4902：行数据带 exit_code/errors，构造引用时一并透传，保证
    completed + 非零退出、stalled 等终态在 task_ref/result_ref 上可见。
    """
    out = {}
    if not repo_keys:
        return out
    # P4：agent_tasks 归 runtime 域 —— 语句与排序口径都在该域 public
    from src.domains.runtime import public as _rt_public
    try:
        rows = _rt_public.segment_task_rows_any(repo_keys, seqs)
    except Exception as exc:  # noqa: BLE001 - 任务引用失败按 unavailable 呈现，不阻塞 pipeline
        log.debug(f"load_segment_task_refs: task refs unavailable: {exc}")
        return out
    for tid, seq, st, rt, exit_code, errors in rows:
        try:
            seq_i = int(seq)
        except (TypeError, ValueError):
            continue
        # Issue #4902：任务引用必须透传 exit_code/errors，否则 completed + 非零退出
        # 在 task_ref/result_ref 仍会被当作成功完成。
        out[seq_i] = (
            build_task_ref(tid, st, exit_code=exit_code, errors=errors, result_text=rt),
            build_result_ref(st, rt, exit_code=exit_code, errors=errors),
        )
    return out


def _pipeline_segment_seqs(pipeline):
    """提取 pipeline 各段 seq（供任务引用按需取数）。"""
    seqs = []
    for seg in (pipeline.get("segments") or []) if isinstance(pipeline, dict) else []:
        if isinstance(seg, dict):
            seqs.append(seg.get("seq"))
    return seqs


_DELIVERY_AGENTS = ("coding", "sre")
# 交付证据必须带「可定位的产物值」，不能凭任意 artifacts/actions 或裸词
# commit/branch/sha 就判已交付（Issue #4902 复审）。
_DELIVERY_PATTERNS = (
    # GitCode/GitLab `merge_requests/123`、GitHub API `pulls/123`、页面 `pull/123` 均算交付。
    re.compile(r"\b(?:pulls?|merge_requests?)/\d+\b", re.I),
    re.compile(r"\b(?:pull\s*request|merge\s*request|pr|mr)\s*[#:]?\s*\d+\b", re.I),
    re.compile(r"\bcommit(?:_sha)?\s*[:=#]?\s*[0-9a-f]{7,40}\b", re.I),
    re.compile(r"\b(?:sha|revision)\s*[:=#]?\s*[0-9a-f]{7,40}\b", re.I),
)

# 分支证据只认 `branch:`/`分支:` 上下文或**整词**分支名（Issue #4902 复审）：
# `docs/issue/fix/part.md`、`dev/fix/thing`、`abc/fix/x` 里的 `fix/x` 是路径片段，
# 不是分支；裸的 `feature/foo` 这类合法分支名则必须仍被识别。
_BRANCH_CONTEXT_RE = re.compile(
    r"\bbranch\s*[:=]\s*(?P<value>[A-Za-z0-9._/-]{2,})", re.I)
_BRANCH_CONTEXT_CN_RE = re.compile(
    r"分支\s*[:：]?\s*(?P<value>[A-Za-z0-9._-]+/[A-Za-z0-9._/-]+)")
# `branch: none` / `branch: not created (push rejected)` 是否定文本，不是分支。
_NEGATIVE_BRANCH_HEADS = frozenset(
    {"none", "null", "nil", "na", "n/a", "no", "not", "tbd", "unknown",
     "rejected", "aborted", "failed", "missing", "absent", "unset", "deleted"})
_BRANCH_TOKEN_RE = re.compile(
    # 前向边界排除路径/单词中段：`abc/fix/x` 的 `fix` 前是 `/`，不会从那里起匹配。
    r"(?<![\w/.@-])(?:feature|feat|fix|hotfix|release|chore)/"
    r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*(?![\w/.-])",
    re.I)
_FILE_EXT_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def _is_negative_branch(value) -> bool:
    """`branch:` 后是否是否定/占位值（none/not-created/no_branch…），而非真实分支。

    Issue #4902 复审：否定词可能以 `-`/`_` 连接（`not-created`、`not_created`、
    `no_branch`），必须先归一为空白再按 token 比对；`rejected`/`aborted`/`failed`
    等失败占位值同样不是分支交付证据。
    """
    text = str(value or "").strip().lower()
    if not text:
        return True
    tokens = re.split(r"[-_/\s]+", text)
    tokens = [t for t in tokens if t]
    if not tokens:
        return True
    head = tokens[0]
    return text in _NEGATIVE_BRANCH_HEADS or head in _NEGATIVE_BRANCH_HEADS


def _has_branch_evidence(text: str) -> bool:
    """文本中是否存在分支交付证据（`branch:` 上下文或整词分支名）。

    `branch:` 后必须是否定词之外的值；整词分支名排除文件扩展名
    （如 `feature/foo.md`），避免把文档路径/否定结论当分支。
    若文本出现显式 `branch:` 上下文且其值全部为否定（`branch: none;
    feature/foo not pushed`），则否定声明优先，不再回退整词 token 兜底。
    """
    context_negative = False
    for pattern in (_BRANCH_CONTEXT_RE, _BRANCH_CONTEXT_CN_RE):
        for match in pattern.finditer(text):
            if not _is_negative_branch(match.group("value")):
                return True
            context_negative = True
    if context_negative:
        return False
    for match in _BRANCH_TOKEN_RE.finditer(text):
        if not _FILE_EXT_RE.search(match.group(0)):
            return True
    return False


def _delivery_text_of(value) -> str:
    """交付证据摊平：复用终态模块的文本摊平口径（dict/list/str 统一为可检索文本）。"""
    from src.domains.runtime.public import terminal_text_of
    return terminal_text_of(value)


_NON_DELIVERY_SEGMENT_STATUSES = frozenset({"skipped", "cancelled", "canceled"})


def _pipeline_has_delivery(pipeline) -> bool:
    """从 coding/sre 段的产物与结论推断是否有 PR/分支/commit 交付证据。

    PR 事件本身按设计不进入 issue 段（entity_type='pull_request' 被过滤），
    因此以 agent 结构化产物（artifacts/actions）与结论文本为证据来源。
    证据必须包含可定位的值（PR 编号/链接、commit sha、分支名），
    裸词或与交付无关的 artifacts 不算（避免抑制真实 no_delivery）。
    skipped/cancelled 段没有实际交付，不参与交付证据（Issue #4902 复审）。
    """
    for seg in (pipeline.get("segments") or []) if isinstance(pipeline, dict) else []:
        if not isinstance(seg, dict):
            continue
        if str(seg.get("agent") or "").lower() not in _DELIVERY_AGENTS:
            continue
        if str(seg.get("status") or "").strip().lower() in _NON_DELIVERY_SEGMENT_STATUSES:
            continue
        out = seg.get("output") or {}
        if not isinstance(out, dict):
            continue
        parts = [_delivery_text_of(out.get(k)) for k in
                 ("artifacts", "actions", "conclusion", "issue_summary", "next_step")]
        text = " ".join(p for p in parts if p)
        if any(pat.search(text) for pat in _DELIVERY_PATTERNS):
            return True
        if _has_branch_evidence(text):
            return True
    return False


def _pipeline_has_delivery_stage(pipeline) -> bool:
    """是否存在实际执行的 coding/sre 交付段（skipped/cancelled 不算）。"""
    return any(
        str(seg.get("agent") or "").lower() in _DELIVERY_AGENTS
        and str(seg.get("status") or "").strip().lower()
        not in _NON_DELIVERY_SEGMENT_STATUSES
        for seg in (pipeline.get("segments") or [])
        if isinstance(seg, dict))


def attach_completion_mismatch(pipeline, stage, task_status, issue_state=""):
    """Issue #4902：completed 但未交付时显式暴露 mismatch（不再静默）。

    Issue #5361：Issue 终态（closed/cancelled 或 stage/task_status 终态）时抑制
    mismatch（``mismatch_reasons`` 不含 ``stage_not_advanced``），且 ``stage_not_advanced``
    仅作诊断项，不再复用 stalled 语义（不回写 ``stalled``/``stall_state``）。
    """
    if not isinstance(pipeline, dict):
        return pipeline
    from src.domains.runtime.public import completion_mismatch
    review = pipeline.get("review_status") or derive_review_status(stage, task_status)
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    verdict = completion_mismatch(
        pipeline_status=pipeline.get("status") or "",
        review_status=review,
        has_delivery=_pipeline_has_delivery(pipeline),
        delivery_stage_present=_pipeline_has_delivery_stage(pipeline),
        # Issue #4902 Spec：completed 且需求仍在途即暴露 stage_not_advanced，
        # 不得因停滞宽限（stall_state=grace/running）而静默吞掉；人工闸门
        # pending_review / 取消 / 等待用户等暂停态抑制 mismatch。
        suppressed=review in (
            REVIEW_STATUS_PENDING_REVIEW,
            REVIEW_STATUS_CANCELLED,
            REVIEW_STATUS_AWAITING_INPUT,
        ),
        # Issue #5361：Issue 已终态（含 VCS closed）只抑制 stage_not_advanced，
        # no_delivery 等真实交付诊断保留。
        terminal=terminal,
    )
    pipeline["mismatch"] = bool(verdict["mismatch"])
    pipeline["mismatch_reasons"] = list(verdict["mismatch_reasons"])
    return pipeline


def attach_seq_domain_mismatch(pipeline, latest_event=None):
    """Issue #5378：读数域与最新事件域不一致时输出独立可判定信号。

    与 #4902 的 completion `mismatch`（completed 未交付）分字段，避免语义混用：
    - `seq_domain_mismatch`：本次 pipeline 读数域未包含仍存在的 live 事件域；
    - `seq_domain_mismatch_reasons`：可判定原因（显式枚举，不靠自由文本）。

    判据仅为「读数域（`seq_sources`）不含 live，且该 Issue 仍有 live 事件」——两个
    序列域各自独立，本函数**不比较两域 seq 的时序大小**，故 reason 采用中性命名。
    典型触发：`seq_domain=archive` 显式只读档案域，但同一 Issue 已有 live 事件。
    默认 `auto` 在两域并存时走跨域合并（`seq_sources` 含 live），不触发。
    """
    if not isinstance(pipeline, dict):
        return pipeline
    sources = pipeline.get("seq_sources")
    if sources is None:
        _src = pipeline.get("seq_source")
        sources = [_src] if _src else []
    sources = {str(s) for s in sources if s}
    latest_source = str((latest_event or {}).get("seq_source") or "live")
    reasons = []
    live_present = pipeline.get("live_latest_seq") is not None
    if live_present and "live" not in sources:
        if "archive" in sources and latest_source == "live":
            reasons.append("archive_read_domain_excludes_live_events")
        else:
            reasons.append("read_domain_excludes_live_events")
    pipeline["seq_domain_mismatch"] = bool(reasons)
    pipeline["seq_domain_mismatch_reasons"] = reasons
    return pipeline


def enrich_pipeline_business_status(pipeline, stage, task_status, task_refs=None,
                                    issue_state=""):
    """就地叠加需求级业务状态与阶段任务/结果引用（全部新增可选字段）。

    旧字段（issue/summary/status/segments[].output.conclusion 等）语义与
    结构不变；无任务关联的段用显式 unavailable 标注。
    Issue #4902：叠加 finish_reason/terminal/stalled 与 completion mismatch。
    """
    if not isinstance(pipeline, dict):
        return pipeline
    pipeline["issue_stage"] = (stage or "").strip()
    pipeline["issue_task_status"] = (task_status or "").strip()
    pipeline["review_status"] = derive_review_status(stage, task_status)
    refs = task_refs if task_refs is not None else {}
    for seg in pipeline.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        out = seg.get("output")
        if not isinstance(out, dict):
            out = {}
            seg["output"] = out
        try:
            seq_i = int(seg.get("seq") or 0)
        except (TypeError, ValueError):
            seq_i = 0
        pair = refs.get(seq_i)
        if pair:
            out["task_ref"] = pair[0]
            out["result_ref"] = pair[1]
            # Issue #4902 复审（规则 7）：存量事件 completed + 任务侧
            # SELF_REPORTED_STREAM_LOST 时，事件行未落 failure_info 也能按
            # task_ref 的显式 stalled 透出，避免 detail 与 task_ref 自相矛盾。
            if pair[0].get("stalled") and not seg.get("stalled"):
                seg["stalled"] = True
                out["stalled"] = True
        else:
            out["task_ref"] = dict(_UNAVAILABLE_TASK_REF)
            # Issue #6586：失败事件无关联任务时，保留事件侧根据 result/failure_info
            # 生成的 result_ref 摘要，不再一律落 unavailable；无事件侧结果才显式标注。
            if not isinstance(out.get("result_ref"), dict):
                out["result_ref"] = dict(_UNAVAILABLE_RESULT_REF)
    attach_stall_state(pipeline, pipeline.get("segments") or [], stage, task_status,
                       issue_state=issue_state)
    attach_completion_mismatch(pipeline, stage, task_status, issue_state=issue_state)
    return pipeline


# ===================== Issue #4412：阻塞/停摆可观测性（流水线视图） =====================
# 目标：无需询问 Agent，就能在时间线/流水线视图看到阻塞原因、阶段链、最后有效进展
# 与心跳时间。读侧全部 best-effort：可观测性查询失败不得中断流水线响应。

# QA #4412 第二轮：阻塞错误码清单单源 = engine.stall_observe（读侧不再留字面量副本）；
# 任务消息流/运行时快照读侧一律走 domains.runtime.public（API 层不得 import engine 私有）。


def extract_blocked_reason(errors) -> dict:
    """从 agent_tasks.errors 提取结构化 blocked_reason（无则返回空 dict）。"""
    from src.domains.runtime.public import blocked_error_codes
    try:
        errs = _json.loads(errors) if isinstance(errors, str) else errors
    except Exception:
        return {}
    if not isinstance(errs, list):
        return {}
    for entry in errs:
        if not isinstance(entry, dict):
            continue
        reason = entry.get("blocked_reason")
        if isinstance(reason, dict) and reason:
            return reason
        if str(entry.get("error_code") or "") in blocked_error_codes():
            return {"kind": entry.get("error_code"), "message": entry.get("message") or ""}
    return {}


def load_pipeline_observability(repo_keys, events, terminal=False):
    """取最新流水线段任务的进展快照（阻塞原因 + 阶段链 + 最后有效进展 + 心跳）。

    只读、best-effort：无任务/查询失败 → 返回 `{"available": False, ...}` 显式标注，
    不用空值冒充「无异常」。

    Issue #5361：``terminal`` 为 Issue 终态时，``stalled``/``stall`` 经统一入口
    ``resolve_stall_verdict`` 强制非 stalled，与顶层停滞字段同口径。
    """
    out = {"available": False, "blocked": False, "blocked_reason": {},
           "stalled": False, "progress": {}}
    if not repo_keys or not events:
        return out
    seqs = [e.get("seq") for e in (events or []) if isinstance(e, dict) and e.get("seq")]
    if not seqs:
        return out
    from src.domains.runtime import public as _rt_public
    try:
        rows = _rt_public.latest_task_progress_rows_any(repo_keys, seqs)
    except Exception as exc:  # noqa: BLE001 - 可观测性查询失败不阻塞流水线
        log.debug(f"load_pipeline_observability: task rows unavailable: {exc}")
        return out
    latest = {}
    for tid, seq, st, errors, started_at, completed_at, runtime_id in rows or []:
        latest[seq] = {"id": tid, "status": st, "errors": errors,
                       "started_at": started_at, "runtime_id": runtime_id}
    if not latest:
        return out
    last_seq = max(latest)
    task = latest[last_seq]
    task["event_seq"] = last_seq
    reason = extract_blocked_reason(task.get("errors"))
    if reason:
        out["blocked"] = True
        out["blocked_reason"] = reason
    try:
        from src.domains.runtime.public import (
            stall_compute_progress_snapshot as compute_progress_snapshot,
            stall_evaluate as evaluate_stall,
            stall_effective_threshold as effective_threshold,
            stall_threshold_sec, stall_observe_enabled,
        )
        snapshot = {}
        if stall_observe_enabled():
            # QA #4412 第二轮：读侧走 public 单源（latest_task_messages /
            # runtime_snapshot），API 层不再 import engine 私有符号。
            messages = _rt_public.latest_task_messages(task.get("id") or "")
            snapshot = compute_progress_snapshot(
                task, messages, _rt_public.runtime_snapshot(task.get("runtime_id")))
            threshold, _src = stall_threshold_sec({
                "id": task.get("id"), "repo_key": (repo_keys[0] if repo_keys else ""),
                "skill": ""})
            stall = evaluate_stall(snapshot, threshold_sec=effective_threshold(snapshot, threshold))
            # Issue #5361：终态前置门与顶层停滞判定共用同一入口。
            stall = resolve_stall_verdict(stall, terminal=terminal)
            out["stalled"] = bool(stall.get("stalled"))
            out["progress"] = snapshot
            out["stall"] = stall
    except Exception as exc:  # noqa: BLE001 - 进展快照失败不影响阻塞原因展示
        log.debug(f"load_pipeline_observability: progress snapshot unavailable: {exc}")
    out["available"] = True
    return out


def attach_observability(target, repo_keys, events, issue_state="", stage="",
                         task_status=""):
    """把 Issue #4412 可观测性叠加到 pipeline/详情响应（新增可选字段，旧字段不变）。

    阻塞可达性（QA #4412 第二轮）：issue.status 不扩散 blocked 新枚举（cascade
    侧事件/需求状态维持既有词汇），需求级 ``review_status=blocked`` 在此叠加——
    最新任务为 blocked 终态且当前 review_status 非终态时同步标注，让
    ``derive_review_status`` 的 blocked 分支真实可达。

    Issue #5361：传入 Issue 终态信息时，``observability.stalled`` 与顶层停滞字段
    经同一终态前置门收口（终态 → false）。
    """
    if not isinstance(target, dict):
        return target
    terminal = is_issue_terminal(
        stage=stage, task_status=task_status, issue_state=issue_state)
    obs = load_pipeline_observability(repo_keys, events, terminal=terminal)
    target["observability"] = obs
    if obs.get("blocked"):
        holders = [target]
        _pipeline = target.get("pipeline")
        if isinstance(_pipeline, dict):
            holders.append(_pipeline)
        for holder in holders:
            if holder.get("review_status") in (None, "", REVIEW_STATUS_IN_PROGRESS,
                                               REVIEW_STATUS_UNKNOWN):
                holder["review_status"] = REVIEW_STATUS_BLOCKED
    return target
