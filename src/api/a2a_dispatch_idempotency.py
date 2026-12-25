# -*- coding: utf-8 -*-
"""A2A 派发幂等：fingerprint 去重 + closed Issue 门禁（Issue #4909）。

背景（反馈 id 18252）：同一 Issue 相邻 1s 内两次相同 payload 的 a2a_event
会生成两个 task（``t_8b3603497f3f`` / ``t_9d457baffe1a``），第二个在下游已
推进后才启动，造成重复交办。

本模块提供两个单点能力：

1. **fingerprint 幂等**：哨兵键 = ``repository + issue_number + agent +
   payload 规范化摘要``。键写入 events.payload（``dispatch_fingerprint``）并
   同步登记 ``grape_t_a2a_dispatch_fingerprint`` 台账；台账
   ``UNIQUE(repo_key, fingerprint)`` 保证并发多路派发只落一个任务，窗口过期
   后可重派（失败/取消同样允许重派）。
2. **closed Issue 门禁**：派发前读取 Issue 实时状态，closed 即拒绝并落
   ``event_skipped(reason=issue_closed)``，禁止静默建任务。

⚠️ 本模块的去重键命名空间为 ``a2afp:`` / ``dispatch_fingerprint``——与
#4385 PR 评审去重（``prrev:`` / ``_pr_review_dedupe_keys``）完全隔离，禁止
互相复用或改写对方的 key。
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

from src.kernel.config import log
from src.api.pipeline_constants import (
    HANDOFF_RESULT_PENDING_REVIEW,
    NO_CODE_CHANGE_RE,
)

# A13 观测接入（架构守护 S0a 整改 2026-11-30）：指纹幂等台账结果计数。
# 注册失败降级 None 不阻断派发路径；重导入经 registry 锚点复用同一实例
# （模式对齐 stale_uid.py _obs_counter，避免 DuplicateTimeseries 置 None）。
_A2A_FINGERPRINT_ANCHOR = "_grape_runtime_a2a_dispatch_fingerprint_total"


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
    except Exception as _anchor_e:  # noqa: BLE001
        pass
    return _counter


_a2a_fingerprint_total = None
try:  # pragma: no cover - 主控环境必有 prometheus_client，降级分支难在单测覆盖
    _a2a_fingerprint_total = _obs_counter(
        _A2A_FINGERPRINT_ANCHOR,
        "grape_runtime_a2a_dispatch_fingerprint_total",
        "a2a dispatch fingerprint idempotency ledger outcomes (issue #4909)",
        ["operation", "outcome"])
except Exception as _e:  # noqa: BLE001
    _a2a_fingerprint_total = None
    log.warning(f"a2a fingerprint counter unavailable: {type(_e).__name__}: {_e}")


def _metrics_fingerprint_inc(operation: str, outcome: str) -> None:
    """埋点失败不改变幂等判定（Metrics 不可用 = 降级观测）。"""
    if _a2a_fingerprint_total is not None:
        try:
            _a2a_fingerprint_total.labels(operation=operation, outcome=outcome).inc()
        except Exception:  # noqa: BLE001
            log.warning("a2a fingerprint metric bump failed")


__all__ = [
    "A2A_FINGERPRINT_WINDOW_SECONDS",
    "A2A_FINGERPRINT_DUPLICATE_REASON",
    "A2A_ACTIVE_FINGERPRINT_STATUSES",
    "COMMENT_DISPATCH_NAMESPACE",
    "COMMENT_DISPATCH_DUPLICATE_REASON",
    "resolve_comment_dispatch_scope",
    "compute_comment_dispatch_fingerprint",
    "claim_comment_dispatch_fingerprint",
    "bind_comment_dispatch_fingerprint",
    "release_comment_dispatch_fingerprint",
    "record_comment_dispatch_skip",
    "A2A_ISSUE_CLOSED_REASON",
    "A2A_ISSUE_CLOSED_PREMATURELY_REASON",
    "A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON",
    "record_pending_review_fallback",
    "A2A_TASK_CANCELLED_REASON",
    "A2A_TASK_FAILED_REASON",
    "A2A_ISSUE_CLOSED_ERROR_CODE",
    "A2A_TASK_CANCELLED_ERROR_CODE",
    "A2A_TASK_FAILED_ERROR_CODE",
    "A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE",
    "canonical_payload",
    "trigger_comment_id",
    "compute_dispatch_fingerprint",
    "fingerprint_window_seconds",
    "find_fingerprint_duplicate",
    "claim_dispatch_fingerprint",
    "bind_dispatch_fingerprint",
    "release_dispatch_fingerprint",
    "record_fingerprint_skip",
    "record_issue_closed_skip",
    "record_dispatch_block_skip",
    "is_issue_closed_state",
    "CLOSED_ISSUE_STATES",
    "check_issue_closed",
    "check_issue_lifecycle",
    "check_issue_state_consistency",
    # Issue #6227: dispatch-time same-source idempotency (event seq first).
    "A2A_SOURCE_DUPLICATE_REASON",
    "compute_source_dispatch_key",
    "claim_source_dispatch",
    "record_same_source_skip",
    "A2A_ISSUE_STATUS_DRIFT_REASON",
    "ISSUE_TASK_BLOCK_CODES",
    # Issue #5260: closed Issue follow-up handoff gate.
    "A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY",
    "A2A_FOLLOWUP_CONTEXT_MARKERS",
    "detect_followup_semantics",
    "has_followup_semantics",
    "should_allow_closed_dispatch",
    "closed_issue_alternatives",
    # Issue #6521: closed Issue + reviewable associated PR review handoff.
    "A2A_REVIEW_AGENTS",
    "check_associated_pr_reviewable",
    # Issue #6540: QA same-head re-review exemption for comment/registration-only fixes.
    "A2A_COMMENT_ONLY_RECTIFICATION_MARKERS",
    "A2A_RECTIFICATION_ONLY_QUALIFIERS",
    "A2A_RECTIFICATION_SEMANTICS",
    "A2A_NO_CODE_CHANGE_RE",
    "detect_comment_only_rectification",
]

from src.kernel.repo_key import (  # noqa: E402
    A2A_ISSUE_CLOSED as A2A_ISSUE_CLOSED_ERROR_CODE,
    A2A_ISSUE_TERMINAL_IGNORABLE as A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE,
    A2A_TASK_CANCELLED as A2A_TASK_CANCELLED_ERROR_CODE,
    A2A_TASK_FAILED as A2A_TASK_FAILED_ERROR_CODE,
)

# Issue #4913：fingerprint 去重窗口默认 1800s。
# 数值来源（同族常量对齐）：标准档任务超时基线 DEFAULT_TASK_TIMEOUT_SECONDS = 1800s
# （src/domains/runtime/engine/timeout_policy.py:30）。窗口取值 = 任务从派发到终态
# 的最长在途时距，保证「同一执行轮内的重试/重放」始终命中去重（AC：跨 120s 窗口仍
# 合并，docs/issue-4913/spec.md AC1）；窗口之外的同语义派发视为合法新一轮（dup_of
# 不再指向旧事件）。long/xlong/max 档任务建议经 env 同步放大窗口。
# 精确值 <undecided: 需要线上「派发→终态在途时距分布」实测后校准>——1800 为
# 与任务超时基线对齐的估计默认值；可经 A2A_FINGERPRINT_WINDOW_SECONDS 在 1–3600
# 覆盖；窗口外视为合法新一轮派发。
A2A_FINGERPRINT_WINDOW_SECONDS = 1800
A2A_FINGERPRINT_DUPLICATE_REASON = "duplicate_fingerprint"
A2A_ISSUE_CLOSED_REASON = "issue_closed"
# Issue #6102：Issue 已关闭但本任务关联 PR 尚未合入（登记了「合入后自动关闭」的待关闭
# 行仍处 pending/closing）→ 属创建阶段被误提前关闭，与「真实收口」区分返回原因。
A2A_ISSUE_CLOSED_PREMATURELY_REASON = "issue_closed_prematurely"
# Issue #6386：目标 PR 已合入、关联 Issue 已关闭时的派发回落留证码。与真实拒绝
# （issue_closed）分开落 event_skipped，供巡检/消费方区分「未建任务但未静默丢失」。
A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON = "issue_closed_pending_review"
# Issue #5357：把「任务被终止/失败」从「Issue 已关闭」中拆出。两者同属
# Issue 生命周期终态，但触发方与恢复动作不同，调用方必须能分支处理。
A2A_TASK_CANCELLED_REASON = "task_cancelled"
A2A_TASK_FAILED_REASON = "task_failed"
# Issue #5990：平台状态已是终态、但 VCS Issue 仍 open 的同步漂移。
# 与真实关闭（平台 + VCS 双 closed）区分：漂移可经 force=true 重发恢复，
# 真实关闭不允许越过（必须先 reopen VCS Issue）。
A2A_ISSUE_STATUS_DRIFT_REASON = "issue_status_drift"
ISSUE_TASK_BLOCK_CODES = (
    A2A_TASK_CANCELLED_REASON,
    A2A_TASK_FAILED_REASON,
    A2A_ISSUE_CLOSED_REASON,
)
"""A2A 因 Issue 任务/Issue 生命周期被拒的稳定原因码（task_failed 同族预留）。"""

# 参与 fingerprint 的 payload 摘要必须剔除易变字段：同一 payload 1s 内两次
# 派发只因 source_seq/时间戳不同不应被判为不同请求。idempotency_key /
# fingerprint 本身是幂等元数据，不参与摘要（避免「换 key 绕过去重」）。
_VOLATILE_KEYS = frozenset({
    "source_seq", "source_event_seq", "ref_seq", "event_seq", "seq",
    "exclude_event_seq", "timestamp", "ts", "time", "created_at", "updated_at",
    "started_at", "completed_at", "request_id", "req_id", "trace_id", "span_id",
    "delivery_id", "attempt", "retry_count",
    "idempotency_key", "fingerprint", "dispatch_fingerprint",
    "force", "queue", "allow_queue", "run_id", "generation", "nonce",
    "_a2a_queue", "_not_before", "_reissue", "_reissue_from",
})

# 命中即跳过的任务状态；failed/cancelled/timeout 允许立即重派（与 #1770 口径一致）。
_HIT_STATUSES = ("pending", "queued", "dispatched", "running", "completed")
# Issue #4553：A2A 派发指纹只在途拦截，completed 等终态放行重派。
# 评论派发 / 同源派发仍沿用 _HIT_STATUSES（同一评论/同一源事件完成后重投仍去重）。
A2A_ACTIVE_FINGERPRINT_STATUSES = ("pending", "queued", "dispatched", "running")

A2A_FINGERPRINT_TABLE = "grape_t_a2a_dispatch_fingerprint"

# A8 (MR !2638 platform review): single DDL source of truth — reuse the
# migration module constant instead of a second copy that can silently drift.
from src.domains.runtime.migrations.a2a_dispatch_fingerprint import (  # noqa: E402
    DDL as _TABLE_DDL)
# Guard: the table name in the shared DDL must match this module's constant.
assert _TABLE_DDL.split()[5] == A2A_FINGERPRINT_TABLE, "fingerprint DDL drift"

_table_ready = False


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _ensure_table() -> None:
    """台账表惰性建表（迁移未跑/测试库首用兜底），幂等。"""
    global _table_ready
    if _table_ready:
        return
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(_TABLE_DDL)
            db.commit()
        _table_ready = True
    except Exception as exc:  # noqa: BLE001 - 建表失败不阻断去重（退化为事件扫描）
        log.warning(f"a2a fingerprint: ensure ledger table failed (degrade to event scan): {exc}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_ts(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(
            tzinfo=timezone.utc)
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


def fingerprint_window_seconds() -> int:
    raw = str(os.environ.get("A2A_FINGERPRINT_WINDOW_SECONDS") or "").strip()
    if not raw:
        return A2A_FINGERPRINT_WINDOW_SECONDS
    try:
        val = int(raw)
    except ValueError:
        log.warning(f"invalid A2A_FINGERPRINT_WINDOW_SECONDS {raw!r}, fallback to "
                    f"{A2A_FINGERPRINT_WINDOW_SECONDS}")
        return A2A_FINGERPRINT_WINDOW_SECONDS
    if val < 1:
        log.warning("A2A_FINGERPRINT_WINDOW_SECONDS below 1, clamped to 1")
        return 1
    # B2 数值五源（MR !2638 平台复审）：窗口 clamp 上界。
    # <undecided: 需要重复派发实际间隔分布实测定界；3600s 为
    # policy bound（幂等窗不跨小时级重派场景）>。
    if val > 3600:
        log.warning("A2A_FINGERPRINT_WINDOW_SECONDS above 3600, clamped to 3600")
        return 3600
    return val


def _canon(value):
    """递归规范化：dict 按 key 排序并剔除易变键；list 保持顺序。

    Issue #4913：``attachments`` 先走 ``canonical_attachments``（排序 + 去重 + 统一
    url/name/size 键），使同一组附件仅因来源顺序不同不产生不同指纹。
    """
    if isinstance(value, dict):
        out = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            key_s = str(k)
            if key_s in _VOLATILE_KEYS:
                continue
            if key_s == "attachments" and isinstance(v, (list, tuple)):
                from src.kernel.time_utils import canonical_attachments
                out[key_s] = canonical_attachments(v)
            else:
                out[key_s] = _canon(v)
        return out
    if isinstance(value, (list, tuple)):
        return [_canon(v) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return value


def canonical_payload(payload) -> str:
    """payload 规范化 JSON 摘要（排序键 + 紧凑分隔符 + 剔除易变字段）。"""
    if not isinstance(payload, dict):
        payload = {}
    return json.dumps(_canon(payload), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


_TRIGGER_COMMENT_KEYS = (
    "trigger_comment_id", "comment_id", "source_comment_id", "note_id",
)


def trigger_comment_id(payload) -> str:
    """提取本次派发的触发评论 id（Issue #5365：去重键「issue+触发评论+Agent 域」）。

    兼容 payload 顶层键与 ``object_attributes``/``comment``/``note`` 嵌套形态；
    取不到返回空串（保持既有「issue+agent+payload」维度，不改变历史指纹）。
    """
    if not isinstance(payload, dict):
        return ""
    for key in _TRIGGER_COMMENT_KEYS:
        _v = payload.get(key)
        if _v not in (None, ""):
            return str(_v).strip()
    for nest in ("object_attributes", "comment", "note"):
        _obj = payload.get(nest)
        if isinstance(_obj, dict):
            for key in ("id", "noteable_id", "comment_id"):
                _v = _obj.get(key)
                if _v not in (None, ""):
                    return str(_v).strip()
    return ""


def compute_dispatch_fingerprint(repository, issue_number, agent, payload) -> str:
    """派发 fingerprint：``a2afp:<sha256(repository|issue|agent|trigger_comment|payload)>``。

    返回 32 位十六进制摘要（``a2afp:`` 前缀 40 位，落在台账 80 位上界内）。
    Issue #5365：payload 携带触发评论 id 时纳入摘要，使同一 issue 不同触发评论的
    派发相互独立（细粒度避免误伤正常协作）；无评论 id 时摘要与历史口径一致。
    """
    repo = str(repository or "").strip().lower()
    num = str(issue_number or "").strip().lstrip("#")
    role = str(agent or "").strip().lower()
    _cid = trigger_comment_id(payload)
    _cid_part = f"|c:{_cid}" if _cid else ""
    raw = f"{repo}|{num}|{role}{_cid_part}|{canonical_payload(payload)}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return "a2afp:" + digest


def _issue_num(issue_number) -> str:
    return str(issue_number or "").strip().lstrip("#")


# ---------------------------------------------------------------------------
# 评论派发语义幂等（Issue #5480）
# ---------------------------------------------------------------------------
# 同一 issue_comment 被平台以不同 delivery/seq 多次投递时，既有 delivery_id 与
# ``comment:<id>`` 幂等键都覆盖不到；这里以「repo_key + issue_number + 平台评论
# 对象 id + 目标 agent」为语义键，复用同构 fingerprint 台账但使用**独立命名空间**
# ``cmtdisp:``——与 a2a payload 指纹 ``a2afp:`` 完全隔离，禁止互相复用键。
# 评论对象 id 缺失时回退正文 sha256（与 webhook_inbox delivery 摘要同口径）。
COMMENT_DISPATCH_NAMESPACE = "cmtdisp"
COMMENT_DISPATCH_DUPLICATE_REASON = "duplicate_comment_dispatch"


def resolve_comment_dispatch_scope(comment_id, body="") -> str:
    """评论幂等作用域：平台评论对象 id 优先，缺失回退正文 sha256。

    返回 ``cid:<id>`` 或 ``body-sha256:<hex>``。正文摘要口径与
    ``webhook_inbox.delivery_id_from`` 的 ``sha256:<hex>`` 一致（仅前缀区分来源）。
    """
    cid = str(comment_id or "").strip()
    if cid:
        return "cid:" + cid
    digest = hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()
    return "body-sha256:" + digest


def compute_comment_dispatch_fingerprint(repository, issue_number, comment_id,
                                         agent, body="") -> str:
    """评论派发语义指纹：``cmtdisp:<sha256(repo|issue|agent|scope)>``（32 hex）。

    与 ``compute_dispatch_fingerprint`` 同构但命名空间独立；评论对象 id 缺失时
    ``scope`` 回退正文 sha256，保证同正文重投仍合并。
    """
    repo = str(repository or "").strip().lower()
    num = _issue_num(issue_number)
    role = str(agent or "").strip().lower()
    scope = resolve_comment_dispatch_scope(comment_id, body)
    raw = f"{repo}|{num}|{role}|{scope}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return COMMENT_DISPATCH_NAMESPACE + ":" + digest


def claim_comment_dispatch_fingerprint(repo_key: str, issue_number, agent: str,
                                       fingerprint: str,
                                       window_seconds: int | None = None) -> tuple:
    """评论派发语义闸门抢占（复用 fingerprint 台账，独立命名空间键）。

    返回 ``("claimed", 0)`` / ``("duplicate", {...})`` / ``("degraded", 0)``。
    台账 ``UNIQUE(repo_key, fingerprint)`` 保证并发同评论同 agent 仅一路成功；
    绑定事件 failed/cancelled/timeout（不在命中态集合）或窗口过期时自动回收占位，
    允许立即重派。
    """
    return claim_dispatch_fingerprint(repo_key, issue_number, agent, fingerprint,
                                      window_seconds)


def bind_comment_dispatch_fingerprint(repo_key: str, fingerprint: str, event_seq: int,
                                      status: str = "running") -> bool:
    """绑定评论派发语义指纹到实际事件 seq。"""
    return bind_dispatch_fingerprint(repo_key, fingerprint, event_seq, status)


def release_comment_dispatch_fingerprint(repo_key: str, fingerprint: str) -> None:
    """事件落库/入队失败时释放评论语义占位，避免窗口内后续派发被阻塞。"""
    release_dispatch_fingerprint(repo_key, fingerprint)


def record_comment_dispatch_skip(repo_key: str, issue_number, agent: str,
                                 fingerprint: str, info: dict,
                                 comment_id="", body_sha256="",
                                 event_type="issue_comment") -> str:
    """重复评论派发跳过留痕（event_skipped reason=duplicate_comment_dispatch）。"""
    _seq = int((info or {}).get("seq") or 0)
    detail = (f"target={agent} comment_id={comment_id or ''} "
              f"body_sha256={body_sha256 or ''} fingerprint={fingerprint} "
              f"existing_seq={_seq} status={(info or {}).get('status', '')}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, event_type or "issue_comment",
            COMMENT_DISPATCH_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"comment dispatch fingerprint: record skip failed: {exc}")
    return detail


# ---------------------------------------------------------------------------
# 事件账本扫描（预检 / 台账缺失时兜底）
# ---------------------------------------------------------------------------

def find_fingerprint_duplicate(repo_key: str, issue_number, agent: str,
                               fingerprint: str, window_seconds: int | None = None,
                               exclude_seq: int = 0, statuses=None) -> dict:
    """窗口内同 fingerprint 的已派发事件（A13：结果单点埋点）。

    扫描 events 近期行（seq DESC 有界），payload 兼容紧凑/带空格两种序列化形态；
    created_at 经 ``normalize_event_time`` 归一后比对窗口。查询异常返回 {}（放行，
    由原子台账兜底）。
    """
    out = _find_fingerprint_duplicate_impl(repo_key, issue_number, agent,
                                           fingerprint, window_seconds,
                                           exclude_seq, statuses)
    _metrics_fingerprint_inc("find", "hit" if out else "miss")
    return out


def _find_fingerprint_duplicate_impl(repo_key: str, issue_number, agent: str,
                                     fingerprint: str, window_seconds: int | None = None,
                                     exclude_seq: int = 0, statuses=None) -> dict:
    if not (repo_key and fingerprint):
        return {}
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    if window <= 0:
        return {}
    cutoff = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta
    cutoff = cutoff - timedelta(seconds=window)
    num = _issue_num(issue_number)
    compact = f'%"dispatch_fingerprint":"{fingerprint}"%'
    spaced = f'%"dispatch_fingerprint": "{fingerprint}"%'
    try:
        from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
        with _es_lock:
            c = _es_db.cursor()
            c.execute(
                "SELECT seq, status, created_at, payload FROM events "
                "WHERE repo_key=? AND issue_id IN (?, ?) AND event_type='a2a_event' "
                # B2 数值五源（MR !2638 平台复审）：<undecided: 需要 events
                # 表行数与 payload LIKE 查询 p95 及窗口内命中率实测定界；
                # 200 行为有界扫描 policy bound，台账 UNIQUE 键兜底漏扫>。
                "AND (payload LIKE ? OR payload LIKE ?) ORDER BY seq DESC LIMIT 200",
                (repo_key, f"#{num}", num, compact, spaced))
            rows = c.fetchall() or []
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: event scan failed (allow-through): {exc}")
        return {}
    _allowed = tuple(statuses) if statuses else _HIT_STATUSES
    for seq, status, created_at, payload_raw in rows:
        if exclude_seq and int(seq or 0) == int(exclude_seq):
            continue
        if str(status or "").strip() not in _allowed:
            continue
        try:
            _p = json.loads(payload_raw or "{}")
        except Exception:
            _p = {}
        if not isinstance(_p, dict):
            continue
        if str(_p.get("dispatch_fingerprint") or "") != fingerprint:
            continue
        # agent 维度已在 fingerprint 内，无需重复比对。窗口按事件创建时间判定。
        dt = _parse_ts(created_at)
        if dt is None or dt < cutoff:
            continue
        return {"seq": int(seq or 0), "status": str(status or ""),
                "created_at": created_at, "fingerprint": fingerprint,
                "dup_of": int(seq or 0), "handoff_seq": int(seq or 0),
                "dedup_reason": "fingerprint"}
    return {}


# ---------------------------------------------------------------------------
# 台账：UNIQUE(repo_key, fingerprint) 原子占位（并发唯一 + 窗口过期重派）
# ---------------------------------------------------------------------------

def _row_id(repo_key: str, fingerprint: str) -> str:
    return hashlib.sha256(f"{repo_key}|{fingerprint}".encode("utf-8")).hexdigest()[:32]


def claim_dispatch_fingerprint(repo_key: str, issue_number, agent: str,
                               fingerprint: str, window_seconds: int | None = None,
                               bind_event_seq: int = 0,
                               claim_timeout_seconds: int | None = None,
                               hit_statuses=None) -> tuple:
    """尝试占位 fingerprint（A13：结果单点埋点）。

    返回 ``("claimed", 0)`` 表示本路派发获得执行权；
    ``("duplicate", {"seq": N, "status": "...", "fingerprint": ...})`` 表示窗口内
    已有派发（同键并发只有一路成功）；``("degraded", 0)`` 表台账不可用时放行。

    ``bind_event_seq`` 非 0 时把「校验 + 绑定 running」合并进同一台账事务：
    首次 INSERT 直接用该 seq 落 ``event_seq``/``status=running``，窗口过期或失败
    回收的 UPDATE 也一次性绑定该 seq，避免 claim 与 bind 分属两次事务期间崩溃
    残留 ``event_seq=0`` 空占位阻塞后续合法重派（Issue #6227 复审）。

    ``claim_timeout_seconds`` 非空时，未绑定事件（``event_seq=0``）的占位在超过
    该时长后允许原子回收——覆盖「claim 后、事件落库前进程中断」留下的空占位
    （Issue #7007 生命周期锚：TTL 是月度窗口，不能让一次崩溃阻塞整段 TTL）。
    """
    out = _claim_dispatch_fingerprint_impl(repo_key, issue_number, agent,
                                           fingerprint, window_seconds,
                                           bind_event_seq=bind_event_seq,
                                           claim_timeout_seconds=claim_timeout_seconds,
                                           hit_statuses=hit_statuses)
    _metrics_fingerprint_inc("claim", str(out[0] or "unknown"))
    return out


def _claim_dispatch_fingerprint_impl(repo_key: str, issue_number, agent: str,
                                     fingerprint: str, window_seconds: int | None = None,
                                     bind_event_seq: int = 0,
                                     claim_timeout_seconds: int | None = None,
                                     hit_statuses=None) -> tuple:
    if not (repo_key and fingerprint):
        return "claimed", 0
    _hit_statuses = tuple(hit_statuses) if hit_statuses else _HIT_STATUSES
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    _ensure_table()
    now = _now_iso()
    cutoff = datetime.now(timezone.utc).replace(microsecond=0)
    from datetime import timedelta
    cutoff_s = (cutoff - timedelta(seconds=max(window, 1))).isoformat()
    _claim_cutoff_s = ""
    _claim_timeout = int(claim_timeout_seconds or 0)
    if _claim_timeout > 0:
        _claim_cutoff_s = (cutoff - timedelta(seconds=_claim_timeout)).isoformat()
    num = _issue_num(issue_number)
    _row = _row_id(repo_key, fingerprint)
    try:
        _bind_seq = int(bind_event_seq or 0)
    except (TypeError, ValueError):
        _bind_seq = 0
    # 绑定语义：bind_event_seq>0 即「校验加锁 + 置 running」同事务落定。
    _init_event_seq = _bind_seq if _bind_seq > 0 else 0
    _init_status = "running" if _bind_seq > 0 else "claimed"
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            # 1) 首次插入（唯一键兜底并发）：INSERT 失败即已有行。
            try:
                c.execute(
                    "INSERT INTO grape_t_a2a_dispatch_fingerprint "
                    "(id, repo_key, fingerprint, issue_id, agent_type, event_seq, status, "
                    "window_seconds, first_seen_at, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (_row, repo_key, fingerprint, f"#{num}", str(agent or ""),
                     _init_event_seq, _init_status, window, now, now))
                db.commit()
                return "claimed", 0
            except Exception:  # noqa: BLE001 - 唯一键冲突/方言差异统一走复查
                try:
                    db.rollback()
                except Exception:
                    pass
            # 2) 已有行：窗口过期 / 空占位超时则条件 UPDATE 抢占（原子，只有一路
            # rowcount=1）。空占位（event_seq=0）用 claim 超时单独判定，避免 TTL
            # 窗口内一次「claim 后崩溃」阻塞整段窗口（Issue #7007）。
            _reclaim_where = "first_seen_at < ?"
            _reclaim_params = [cutoff_s]
            if _claim_cutoff_s:
                _reclaim_where += " OR (event_seq=0 AND first_seen_at < ?)"
                _reclaim_params.append(_claim_cutoff_s)
            c.execute(
                "UPDATE grape_t_a2a_dispatch_fingerprint "
                "SET last_seen_at=?, event_seq=?, status=?, window_seconds=?, "
                "first_seen_at=? WHERE repo_key=? AND fingerprint=? AND ("
                + _reclaim_where + ")",
                (now, _init_event_seq, _init_status, window, now,
                 repo_key, fingerprint, *_reclaim_params))
            if int(getattr(c, "rowcount", 0) or 0) > 0:
                db.commit()
                return "claimed", 0
            db.commit()
            c.execute(
                "SELECT event_seq, status, first_seen_at FROM "
                "grape_t_a2a_dispatch_fingerprint WHERE repo_key=? AND fingerprint=? LIMIT 1",
                (repo_key, fingerprint))
            row = c.fetchone()
        if row:
            _seq = int(row[0] or 0)
            _status = str(row[1] or "")
            # 占位尚未绑定事件（seq=0/claimed）→ 视为同窗口在途，返回幂等。
            if _seq <= 0:
                return "duplicate", {"seq": _seq, "status": _status or "claimed",
                                     "fingerprint": fingerprint,
                                     "dup_of": _seq, "handoff_seq": _seq,
                                     "dedup_reason": "fingerprint"}
            # 台账行可能指向已被清理/删除的事件（窗口过期清理、测试库 reset、
            # 历史 task 清理）→ 回读事件真实状态：
            # 活跃/完成才判重复；failed/cancelled/timeout 或事件不存在 → 重新占位放行。
            _event_status = ""
            try:
                from src.domains.runtime.event_store import db as _es_db, db_lock as _es_lock
                with _es_lock:
                    _ec = _es_db.cursor()
                    _ec.execute("SELECT status FROM events WHERE seq=? AND repo_key=? LIMIT 1",
                                (_seq, repo_key))
                    _er = _ec.fetchone()
                if _er:
                    _event_status = str(_er[0] or "")
            except Exception as _ee:  # noqa: BLE001
                log.warning(f"a2a fingerprint: read bound event state failed seq={_seq}: {_ee}")
            if _event_status in _hit_statuses:
                db, lock = _rt_pair()
                with lock:
                    _c = db.cursor()
                    _c.execute(
                        "UPDATE grape_t_a2a_dispatch_fingerprint SET status=?, last_seen_at=? "
                        "WHERE repo_key=? AND fingerprint=?",
                        (_event_status, now, repo_key, fingerprint))
                    db.commit()
                return "duplicate", {"seq": _seq, "status": _event_status,
                                     "fingerprint": fingerprint,
                                     "dup_of": _seq, "handoff_seq": _seq,
                                     "dedup_reason": "fingerprint"}
            # 可重试/已失效 → 原子回收占位（条件 event_seq=旧值，避免与并发抢占打架）。
            db, lock = _rt_pair()
            with lock:
                _c = db.cursor()
                _c.execute(
                    "UPDATE grape_t_a2a_dispatch_fingerprint "
                    "SET event_seq=?, status=?, last_seen_at=?, first_seen_at=? "
                    "WHERE repo_key=? AND fingerprint=? AND event_seq=?",
                    (_init_event_seq, _init_status, now, now, repo_key, fingerprint, _seq))
                _ok = int(getattr(_c, "rowcount", 0) or 0) > 0
                db.commit()
            if _ok:
                return "claimed", 0
            return "duplicate", {"seq": _seq, "status": _event_status or _status,
                                 "fingerprint": fingerprint,
                                 "dup_of": _seq, "handoff_seq": _seq,
                                 "dedup_reason": "fingerprint"}
        return "claimed", 0
    except Exception as exc:  # noqa: BLE001 - 台账异常退化到事件扫描/放行
        log.warning(f"a2a fingerprint: claim ledger degraded (allow-through): {exc}")
        return "degraded", 0


def bind_dispatch_fingerprint(repo_key: str, fingerprint: str, event_seq: int,
                              status: str = "running") -> bool:
    """把台账占位绑定到真实事件 seq（派发台账唯一映射）。"""
    if not (repo_key and fingerprint and event_seq):
        return False
    _ensure_table()
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "UPDATE grape_t_a2a_dispatch_fingerprint SET event_seq=?, status=?, "
                "last_seen_at=? WHERE repo_key=? AND fingerprint=?",
                (int(event_seq), str(status or "running"), _now_iso(),
                 repo_key, fingerprint))
            db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: bind event failed seq={event_seq}: {exc}")
        return False


def upsert_dispatch_fingerprint(repo_key: str, fingerprint: str,
                                issue_number, agent: str, event_seq: int,
                                status: str = "running",
                                window_seconds: int | None = None) -> bool:
    """把台账行绑定到事件，缺失时新建（force 首派无占位行时不会命中 0 行）。

    与 ``bind_dispatch_fingerprint`` 只 UPDATE 不同：force 跳过 claim 后可能既无
    占位也无旧绑定，这里的插入保证锚始终建立；已有行则刷新 event_seq/status，
    并把 first_seen_at 推进到本次，让 TTL 从最新交棒事件起算。
    """
    if not (repo_key and fingerprint and event_seq):
        return False
    window = fingerprint_window_seconds() if window_seconds is None else int(window_seconds)
    num = _issue_num(issue_number)
    _ensure_table()
    now = _now_iso()
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()

            def _refresh_binding():
                c.execute(
                    "UPDATE grape_t_a2a_dispatch_fingerprint "
                    "SET event_seq=?, status=?, last_seen_at=?, first_seen_at=?, "
                    "window_seconds=? WHERE repo_key=? AND fingerprint=?",
                    (int(event_seq), str(status or "running"), now, now, window,
                     repo_key, fingerprint))

            _refresh_binding()
            if int(getattr(c, "rowcount", 0) or 0) == 0:
                try:
                    c.execute(
                        "INSERT INTO grape_t_a2a_dispatch_fingerprint "
                        "(id, repo_key, fingerprint, issue_id, agent_type, event_seq, "
                        "status, window_seconds, first_seen_at, last_seen_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (_row_id(repo_key, fingerprint), repo_key, fingerprint,
                         f"#{num}", str(agent or ""), int(event_seq),
                         str(status or "running"), window, now, now))
                except Exception:  # noqa: BLE001 - 并发插入撞唯一键 → 再 UPDATE
                    db.rollback()
                    _refresh_binding()
            db.commit()
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: upsert bind failed seq={event_seq}: {exc}")
        return False


def release_dispatch_fingerprint(repo_key: str, fingerprint: str) -> None:
    """事件落库失败时释放占位，避免窗口内后续派发被空占位长期阻塞。"""
    if not (repo_key and fingerprint):
        return
    try:
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "DELETE FROM grape_t_a2a_dispatch_fingerprint "
                "WHERE repo_key=? AND fingerprint=? AND event_seq=0",
                (repo_key, fingerprint))
            db.commit()
        _metrics_fingerprint_inc("release", "released")
    except Exception as exc:  # noqa: BLE001
        _metrics_fingerprint_inc("release", "failed")
        log.warning(f"a2a fingerprint: release placeholder failed: {exc}")


# ---------------------------------------------------------------------------
# 留痕
# ---------------------------------------------------------------------------

def record_fingerprint_skip(repo_key: str, issue_number, agent: str,
                            fingerprint: str, info: dict) -> str:
    """重复 fingerprint 跳过留痕（event_skipped + 日志），字段固定可读。"""
    _seq = int((info or {}).get("seq") or 0)
    detail = (f"target={agent} fingerprint={fingerprint} existing_seq={_seq} "
              f"status={(info or {}).get('status', '')}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_FINGERPRINT_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: record skip failed: {exc}")
    return detail


def record_issue_closed_skip(repo_key: str, issue_number, agent: str,
                             state: str = "closed", source: str = "",
                             followup_source: str = "") -> str:
    """closed Issue 拒绝/放行留痕（event_skipped + 日志）。

    Issue #5260：``followup_source`` 非空表示携带显式后续语义而放行，留痕里
    同时记录放行依据（force / context:<marker>），供审计区分「拒绝」与「豁免」。
    """
    return record_dispatch_block_skip(
        repo_key, issue_number, agent, A2A_ISSUE_CLOSED_REASON,
        task_status=state, issue_state="closed", source=source,
        source_detail=(f"followup={followup_source}" if followup_source else ""))


def record_dispatch_block_skip(repo_key: str, issue_number, agent: str,
                               code: str, *, task_status: str = "",
                               issue_state: str = "", source: str = "",
                               source_detail: str = "",
                               terminal_type: str = "",
                               gitcode_state: str = "",
                               consistent=None, recoverable=None,
                               ignorable=None) -> str:
    """Issue #5357：任务/Issue 生命周期拒绝派发的统一留痕。

    ``code`` ∈ ``ISSUE_TASK_BLOCK_CODES``；detail 固定带 task_status / issue_state，
    调用方与巡检可直接区分「任务被终止」与「Issue 已关闭」。Issue #6047：归一后的
    ``source``（vcs / platform_task）之外同时落 ``source_detail``（原始来源如
    ``issue.status``）供审计。
    """
    _code = str(code or A2A_ISSUE_CLOSED_REASON)
    detail = (f"target={agent} reason={_code} task_status={task_status or ''} "
              f"issue_state={issue_state or ''} source={source or ''}"
              + (f" state_source_detail={source_detail}" if source_detail else "")
              # Issue #6181：终态结构化字段入留痕，巡检可直接判定忽略/人工重开。
              + (f" terminal_type={terminal_type}" if terminal_type else "")
              + (f" gitcode_state={gitcode_state}" if gitcode_state else "")
              + (f" consistent={bool(consistent)}" if consistent is not None else "")
              + (f" recoverable={bool(recoverable)}" if recoverable is not None else "")
              + (f" ignorable={bool(ignorable)}" if ignorable is not None else ""))
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", _code, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a fingerprint: record {_code} skip failed: {exc}")
    return detail


def record_pending_review_fallback(repo_key: str, issue_number, agent: str,
                                   pr_number, repository: str,
                                   block_code: str) -> str:
    """Issue #6386：已合入 PR 的 closed Issue 回落 pending-review 的持久化留证。

    与 ``record_dispatch_block_skip`` 的拒绝留痕分开落码：响应不被消费时，
    event_skipped 仍可按此码查到该回落（含 PR 号/目标 agent/仓库），
    避免修复项静默丢失。
    """
    detail = (f"target={agent} "
              f"reason={A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON} "
              f"pr={pr_number or ''} repository={repository} "
              f"block_code={block_code} fallback={HANDOFF_RESULT_PENDING_REVIEW}")
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_ISSUE_CLOSED_PENDING_REVIEW_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"a2a fingerprint: record pending_review fallback failed: {exc}")
    return detail


# ---------------------------------------------------------------------------
# Issue #6227：派发入口同源幂等（event seq 优先，a2a 业务去重键兜底）
# ---------------------------------------------------------------------------

A2A_SOURCE_DUPLICATE_REASON = "duplicate_same_source"

# 源事件 seq 字段优先级：结构化 handoff 首选 source_event_seq，兼容既有
# source_seq / ref_seq。逐字段取第一个非零值。
_SOURCE_SEQ_KEYS = ("source_event_seq", "source_seq", "ref_seq")
# a2a 业务去重键兜底字段（payload 内）；与 _VOLATILE_KEYS 中剔除的派生键不同，
# 这些是落库时显式写入的业务幂等标识。
_SOURCE_BIZ_KEYS = ("idempotency_key", "dispatch_fingerprint", "fingerprint")

# Issue #7406：同一源事件可扇往不同目标场景/节点，目标维度和 source_seq 一起
# 描述一次派发；缺这两维时交棒会被折叠成同源重复。
_SOURCE_SCENE_KEYS = ("target_scene_id", "target_scene", "scene_id")
_SOURCE_NODE_KEYS = ("target_node", "node_id", "node")


def _source_target_scope(payload, target_scene_id: str = "",
                         target_node: str = "") -> tuple:
    """取源派发的目标场景/节点：payload 显式优先，入参作为缺省回落。"""
    _p = payload if isinstance(payload, dict) else {}
    scene = ""
    for _key in _SOURCE_SCENE_KEYS:
        scene = str(_p.get(_key) or "").strip()
        if scene:
            break
    if not scene:
        scene = str(target_scene_id or "").strip()
    node = ""
    for _key in _SOURCE_NODE_KEYS:
        node = str(_p.get(_key) or "").strip()
        if node:
            break
    if not node:
        node = str(target_node or "").strip()
    return scene, node


def _source_seq_and_scope(payload) -> tuple:
    """从 payload 取源事件 seq 与其 scope（无则返回 ``(0, "")``）。

    Issue #6227：同一源事件在同一 scope 内可跨 Issue 关联，scope 参与去重键，
    避免不同 seq 域（live/archive）的同号 seq 被误合并。
    """
    if not isinstance(payload, dict):
        return 0, ""
    for _key in _SOURCE_SEQ_KEYS:
        try:
            _seq = int(payload.get(_key) or 0)
        except (TypeError, ValueError):
            _seq = 0
        if _seq > 0:
            _scope = str(payload.get(f"{_key}_scope")
                         or payload.get("source_seq_scope")
                         or payload.get("ref_seq_scope") or "").strip()
            return _seq, _scope
    return 0, ""


def compute_source_dispatch_key(repository, issue_number, agent, payload,
                                target_scene_id: str = "",
                                target_node: str = "") -> str:
    """同源派发去重键：``a2asrc:<sha256(repo|issue|agent|basis)>``。

    ``basis`` 取值优先级：
    1. **event seq 优先**：payload 源事件 seq（``source_event_seq`` / ``source_seq``
       / ``ref_seq``）非 0 → ``seq:<scope>:<seq>``；
    2. **a2a 业务去重键兜底**：``idempotency_key`` / ``dispatch_fingerprint`` /
       ``fingerprint`` 非空 → ``biz:<key>``；
    3. 两者皆无 → 返回空串（无法判定同源，不拦截；title/summary 仅佐证）。

    Issue #7406：目标场景/节点（payload 显式优先，缺省用入参回落）追加到 basis，
    使同一 source_seq 扇往不同场景的交棒各自成键；目标维度缺失时 basis 与旧格式
    一致，缺场景的旧 payload 行为不变。

    命名空间 ``a2asrc:`` 与落库侧 ``a2afp:`` 指纹台账隔离，互不复用。
    """
    seq, scope = _source_seq_and_scope(payload)
    scene, node = _source_target_scope(payload, target_scene_id, target_node)
    dims = ""
    if scene:
        dims += f":scene:{scene}"
    if node:
        dims += f":node:{node}"
    if seq > 0:
        basis = f"seq:{scope}:{seq}{dims}"
    else:
        _p = payload if isinstance(payload, dict) else {}
        biz = ""
        for _key in _SOURCE_BIZ_KEYS:
            biz = str(_p.get(_key) or "").strip()
            if biz:
                break
        if not biz:
            return ""
        basis = f"biz:{biz}{dims}"
    repo = str(repository or "").strip().lower()
    num = _issue_num(issue_number)
    role = str(agent or "").strip().lower()
    digest = hashlib.sha256(f"{repo}|{num}|{role}|{basis}".encode("utf-8")).hexdigest()[:32]
    return "a2asrc:" + digest


def claim_source_dispatch(repo_key: str, issue_number, agent: str, payload: dict,
                          event_seq: int, window_seconds: int | None = None,
                          target_scene_id: str = "",
                          target_node: str = "") -> tuple:
    """原子抢占「同源派发权」；返回 ``(kind, info)``。

    - ``("claimed", 0)``：本事件获得派发权（已绑定事件 seq）；
    - ``("duplicate", {seq, status, ...})``：同源事件已在 running/completed 窗口内；
    - ``("no_key", 0)``：无同源判据/无事件 seq（放行）；
    - ``("degraded", 0)``：台账异常（放行，由其它门禁兜底）。

    同源判据只取派发入口已携带的 ``payload``（``evt`` 的 payload/payload_raw），
    不再回读 ``events``：evt 未带同源键即视为无法判定同源（no_key 放行），避免
    多余的事件直读。Issue #7406：``target_scene_id`` / ``target_node`` 作为
    payload 缺场景时的回落值参与同源键，调用方通常传解析后的目标场景。
    同源键复用 ``claim_dispatch_fingerprint`` 的
    ``UNIQUE(repo_key, fingerprint)`` 跨进程原子占位，并以 ``bind_event_seq`` 把
    「校验 + 置 running」合并进同一台账事务，杜绝 claim→bind 分属两事务期间崩溃
    残留 ``event_seq=0`` 空占位阻塞合法重派。同一事件 seq 再次到达时台账指向
    自身，按 duplicate 拦截（同一事件只允许一个派发会话）。
    """
    try:
        _seq = int(event_seq or 0)
    except (TypeError, ValueError):
        _seq = 0
    if _seq <= 0:
        return "no_key", 0
    key = compute_source_dispatch_key(
        repo_key, issue_number, agent, payload,
        target_scene_id=target_scene_id, target_node=target_node)
    if not key:
        return "no_key", 0
    kind, info = claim_dispatch_fingerprint(
        repo_key, issue_number, agent, key, window_seconds, bind_event_seq=_seq)
    if kind != "claimed":
        return kind, (info if isinstance(info, dict) else {})
    return "claimed", 0


def record_same_source_skip(repo_key: str, issue_number, agent: str, info: dict,
                            title: str = "", summary: str = "") -> str:
    """同源重复派发跳过留痕（``event_skipped`` + 日志），detail 固定可读。

    title/summary 仅作同源佐证写入 detail（截断），不作为拦截判据本身。
    """
    _seq = 0
    try:
        _seq = int((info or {}).get("seq") or 0)
    except (TypeError, ValueError):
        _seq = 0
    detail = (f"target={agent} existing_seq={_seq} "
              f"status={(info or {}).get('status', '')} "
              f"dedup_reason={(info or {}).get('dedup_reason') or 'same_source'} "
              f"dedup_of_seq={_seq}")
    _t = str(title or "").strip()
    _s = str(summary or "").strip()
    if _t:
        detail += f" title={_t[:80]!r}"
    if _s:
        detail += f" summary={_s[:80]!r}"
    try:
        from src.domains.runtime.event_store import append_skipped_event
        append_skipped_event(
            repo_key, "a2a_event", A2A_SOURCE_DUPLICATE_REASON, detail,
            issue_id=f"#{_issue_num(issue_number)}" if issue_number else "")
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a same-source: record skip failed: {exc}")
    return detail


# ---------------------------------------------------------------------------
# closed Issue 门禁
# ---------------------------------------------------------------------------

# Issue #4913：Issue 原生 state 的终态集合（closed 及平台 done/cancelled/completed
# 变体）。统一小写归一；命中即按 closed 门禁拒发（reason=issue_closed），不建 task。
CLOSED_ISSUE_STATES = ("closed", "cancelled", "canceled", "done", "completed")


def is_issue_closed_state(state) -> bool:
    """Issue 状态是否 closed/终态（大小写/空白归一；兼容 dict 形态）。"""
    if isinstance(state, dict):
        state = state.get("state") or state.get("status") or ""
    return str(state or "").strip().lower() in CLOSED_ISSUE_STATES


def check_issue_closed(repo_key: str, issue_number, state_reader=None) -> tuple:
    """返回 ``(closed: bool, state: str, source: str)``。

    判据优先级：
    1. 调用方注入的 ``state_reader``（测试/离线场景）；
    2. 运行库 ``issue.status == 'closed'``（平台内部已标注关闭）；
    3. VCS 实时状态（权威，经 ``issues_center._issue_repo_state_closed``）。

    读失败一律 fail-open（``closed=False``），与既有 cancel/终态门禁同口径，
    避免 DB/VCS 抖动误杀在途派发。
    """
    if not (repo_key and issue_number):
        return False, "", ""
    if state_reader is not None:
        try:
            _state = state_reader(repo_key, issue_number)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"a2a closed gate: injected reader failed: {exc}")
            return False, "", "reader_error"
        return is_issue_closed_state(_state), str(_state or ""), "reader"
    num = _issue_num(issue_number)
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute("SELECT status FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                      (repo_key, num))
            row = c.fetchone()
        if row and is_issue_closed_state(row[0]):
            return True, str(row[0] or ""), "issue.status"
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a closed gate: local status read failed: {exc}")
    try:
        from src.domains.runtime.issues_center import _issue_repo_state_closed
        if _issue_repo_state_closed(repo_key, issue_number):
            return True, "closed", "vcs"
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a closed gate: vcs state read failed: {exc}")
    return False, "", ""


def _read_issue_lifecycle_status(repo_key: str, issue_number) -> tuple:
    """读取运行库 Issue 生命周期 ``(status, completed_reason, stage)``。

    返回 ``status=None`` 表示「无该 Issue 行」（调用方走 VCS 兜底）；
    ``("", "", "")`` 表示读取失败（不得据此判定关闭）。读取点已登记
    scripts/p4/read_inventory_baseline.json（读点基线）：本进程 runtime 域库，
    与同文件 :605 ``check_issue_closed`` 同族同口径。
    """
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(
                "SELECT status, completed_reason, stage FROM issue "
                "WHERE repo_key=? AND issue_number=? LIMIT 1",
                (repo_key, _issue_num(issue_number)))
            row = c.fetchone()
        if row:
            return (str(row[0] or "").strip().lower(),
                    str(row[1] or "").strip().lower(),
                    str(row[2] or "").strip().lower())
        return None, "", ""
    except Exception as exc:  # noqa: BLE001
        log.warning(f"a2a lifecycle gate: local status read failed: {exc}")
    return "", "", ""


def _vcs_issue_state(repo_key: str, issue_number) -> str:
    """best-effort 读取 Issue 仓库态（open/closed）；读不到返回 unknown。

    Issue #5990：必须区分 ``open`` 与 ``unknown``——旧实现经
    ``_issue_repo_state_closed``（失败 fail-open 返回 False）把「读失败」误当
    ``open``，会让漂移判定在 VCS 抖动时给出错误的可恢复信号。这里直接用 VCS
    client 读原生 state，只有明确 open/closed 才返回对应值。
    """
    try:
        from src.domains.runtime.issues_center import _pr_vcs_client
        from src.domains.runtime.vcs.api_client import _native_issue_number
        client = _pr_vcs_client(repo_key)
        if client is None:
            return "unknown"
        _num = _native_issue_number(str(issue_number).lstrip("#"))
        if not _num:
            return "unknown"
        state = str(client.get_issue_state(_num) or "").strip().lower()
        return state if state in ("open", "closed") else "unknown"
    except Exception as exc:  # noqa: BLE001
        log.debug(f"a2a lifecycle gate: vcs state read failed: {exc}")
        return "unknown"


# Issue #6181：平台终态类型映射（closed/cancelled/invalid），与既有 CLOSED_ISSUE_STATES
# 判定保持一致，仅用于对外错误体分类，不改终态判定规则。
_TERMINAL_TYPE_BY_STATUS = {
    "closed": "closed",
    "done": "closed",
    "completed": "closed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "invalid": "invalid",
}


def _terminal_type_of(status) -> str:
    """平台状态 → 终态类型（closed/cancelled/invalid）；非终态返回空串。"""
    return _TERMINAL_TYPE_BY_STATUS.get(str(status or "").strip().lower(), "")


def _apply_terminal_fields(out: dict) -> dict:
    """Issue #6181：在生命周期判定结果上派生对外结构化字段（只增不删）。

    既有 ``recoverable`` 布尔保持原值（兼容 #5990 消费方）；新增
    ``terminal_type`` / ``gitcode_state`` / ``consistent`` / ``recovery_action`` /
    ``ignorable`` / ``ignore_code`` 供调用方稳定判定「忽略 / 人工重开」。
    """
    terminal_type = _terminal_type_of(out.get("platform_status"))
    vcs_state = str(out.get("vcs_state") or "")
    platform_closed = bool(out.get("platform_closed"))
    vcs_closed = vcs_state == "closed"
    out["terminal_type"] = terminal_type
    out["gitcode_state"] = vcs_state
    if vcs_state in ("open", "closed"):
        out["consistent"] = (platform_closed == vcs_closed)
    else:
        out["consistent"] = False

    code = str(out.get("code") or "")
    recoverable = bool(out.get("recoverable"))
    nonrecoverable_terminal = (
        code in (A2A_ISSUE_CLOSED_REASON, A2A_ISSUE_CLOSED_PREMATURELY_REASON)
        and not recoverable)
    out["ignorable"] = nonrecoverable_terminal
    if nonrecoverable_terminal:
        out["ignore_code"] = A2A_ISSUE_TERMINAL_IGNORABLE_ERROR_CODE
        out["recovery_action"] = (
            "ignore" if terminal_type == "invalid" else "reopen")
    elif recoverable:
        out["recovery_action"] = "force_retry"
    elif code in (A2A_TASK_FAILED_REASON, A2A_TASK_CANCELLED_REASON):
        out["recovery_action"] = "manual"
    else:
        out["recovery_action"] = "none"
    return out


def _flag_premature_close_if_pending(out: dict, repo_key: str,
                                     issue_number) -> None:
    """Issue #6102：真实收口时若仍有「合入后自动关闭」待关闭登记 → 区分提前关闭。

    PR 未合入却已关闭说明是创建阶段被误提前关闭；探测失败不改变原收口语义。
    """
    if out.get("code") != A2A_ISSUE_CLOSED_REASON:
        return
    try:
        from src.domains.runtime.pr_issue_auto_close import (
            has_pending_close_for_issue,
        )
        if has_pending_close_for_issue(repo_key, issue_number):
            out["code"] = A2A_ISSUE_CLOSED_PREMATURELY_REASON
            out["premature"] = True
    except Exception as exc:  # noqa: BLE001 - 探测失败不改变原 issue_closed 语义
        log.debug(f"a2a lifecycle gate: premature probe failed: {exc}")


def check_issue_lifecycle(repo_key: str, issue_number, state_reader=None) -> dict:
    """Issue #5357 / #5990：派发前组合判定平台状态与 VCS 状态。

    返回 ``{"code", "task_status", "issue_state", "platform_status", "vcs_state",
    "drift", "recoverable", "state_source", "completed_reason"}``；``code`` 为空
    表示放行。

    Issue #5990：真实关闭 = 平台终态 **且** VCS closed；平台终态但 VCS open 是
    「同步漂移」，单独给出 ``drift=True`` / ``recoverable=True``，调用方可用
    ``force=true`` 重发或先 resume/reopen 恢复。VCS 读取失败按 ``unknown``
    处理（不能证明漂移，保持既有 fail-open 语义）。

    优先级：
    1. 平台 ``cancelled`` + VCS closed → ``issue_closed``（真实关闭更终态）；
       平台 ``cancelled`` + VCS open → ``task_cancelled`` + drift/recoverable。
    2. 平台 completed/done/closed + VCS open → ``issue_status_drift``；
       其余平台终态 → ``issue_closed``。
    3. 平台非终态但 VCS 明确 closed → ``issue_closed``。
    """
    out = {"code": "", "task_status": "", "issue_state": "",
           "platform_status": "", "vcs_state": "", "drift": False,
            "recoverable": False, "state_source": "", "state_source_detail": "",
            "completed_reason": ""}
    if not (repo_key and issue_number):
        return _apply_terminal_fields(out)

    status, completed_reason, stage = _read_issue_lifecycle_status(
        repo_key, issue_number)
    _status_missing = status is None
    out["completed_reason"] = completed_reason
    out["platform_status"] = status or ""
    out["stage"] = stage
    # Issue #5990 QA 复审：``platform_closed`` 必须在**所有**返回分支回填——旧实现只在
    # 主路径赋值，注入 ``state_reader`` / 平台无 Issue 行提前 return 时该项缺失，
    # ``check_issue_state_consistency`` 取 bool(None)=False 会把终态平台误判成 open。
    out["platform_closed"] = status in CLOSED_ISSUE_STATES

    # 测试/离线注入的 reader 视为 VCS 权威；仍走组合判定。
    if state_reader is not None:
        closed, state, source = check_issue_closed(
            repo_key, issue_number, state_reader)
        vcs_state = "closed" if closed else "open"
        out["vcs_state"] = vcs_state
        out["vcs_closed"] = closed
        if status in ("cancelled", "canceled"):
            out.update({
                "code": (A2A_ISSUE_CLOSED_REASON if closed
                         else A2A_TASK_CANCELLED_REASON),
                "task_status": "cancelled",
                "issue_state": vcs_state,
                "state_source": "reader",
                "drift": not closed,
                "recoverable": not closed,
            })
        elif closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status or str(state or "").strip().lower(),
                "issue_state": "closed",
                "state_source": source,
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    if _status_missing:
        # 平台无该 Issue 行 → 保持既有 VCS 权威兜底（check_issue_closed 同时被
        # 既有测试注入）。有平台行时不再回退，避免 cancelled 被二次判成 closed。
        closed, state, source = check_issue_closed(repo_key, issue_number)
        out["vcs_state"] = "closed" if closed else "unknown"
        out["vcs_closed"] = bool(closed)
        if closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": str(state or "").strip().lower() or "closed",
                "issue_state": "closed",
                "state_source": source,
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    vcs_state = _vcs_issue_state(repo_key, issue_number)
    out["vcs_state"] = vcs_state
    out["vcs_closed"] = vcs_state == "closed"
    platform_closed = bool(out["platform_closed"])

    if status in ("cancelled", "canceled"):
        _real_closed = vcs_state == "closed"
        _drift = vcs_state == "open"
        out.update({
            "code": (A2A_ISSUE_CLOSED_REASON if _real_closed
                     else A2A_TASK_CANCELLED_REASON),
            "task_status": "cancelled",
            "issue_state": vcs_state,
            "state_source": ("vcs" if _real_closed else "platform_task"),
            "state_source_detail": "issue.status",
            "drift": _drift,
            "recoverable": _drift,
        })
        return _apply_terminal_fields(out)

    if platform_closed:
        if vcs_state == "open":
            out.update({
                "code": A2A_ISSUE_STATUS_DRIFT_REASON,
                "task_status": status,
                "issue_state": "open",
                "state_source": "issue.status",
                "drift": True,
                "recoverable": True,
            })
        else:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status,
                "issue_state": "closed",
                # Issue #6047：平台终态且 VCS 非 open 即视为真实关闭，来源归一为 vcs。
                "state_source": "vcs",
                "state_source_detail": "issue.status",
            })
            _flag_premature_close_if_pending(out, repo_key, issue_number)
        return _apply_terminal_fields(out)

    if vcs_state == "closed":
        out.update({
            "code": A2A_ISSUE_CLOSED_REASON,
            "task_status": status or "closed",
            "issue_state": "closed",
            # Issue #6047：closed 门禁无论细节来源是 VCS / DB issue.status / 注入
            # reader，本质都是「Issue 本身已关闭」，统一归一为 vcs；原始来源保留在
            # state_source_detail 供审计（platform_task 仅承载 cancelled/terminated）。
            "state_source": "vcs",
            "state_source_detail": "vcs",
        })
    # Issue #5990：没有命中终态组合时，保留既有 closed 门禁兜底（含调用方/测试
    # 注入的 VCS reader）。仅 VCS 不可读时回退，避免对已确认 open 的单重复外呼；
    # cancelled 已在上方单独分支，不会再被兜底误判成 closed。
    if (not out["code"] and vcs_state == "unknown"
            and status not in ("cancelled", "canceled")):
        closed, state, source = check_issue_closed(repo_key, issue_number)
        if closed:
            out.update({
                "code": A2A_ISSUE_CLOSED_REASON,
                "task_status": status or str(state or "").strip().lower(),
                "issue_state": "closed",
                "state_source": source,
            })
    _flag_premature_close_if_pending(out, repo_key, issue_number)
    return _apply_terminal_fields(out)


# Issue #5990：只读一致性判定话术（供断言/接口直接复用）。
_STATE_CONSISTENCY_GUIDANCE = {
    "consistent_open": "平台与 VCS 均为 open，状态一致，可正常交办。",
    "consistent_closed": "平台与 VCS 均为关闭（真实关闭）；如需继续请先 reopen Issue。",
    "drift_recoverable": ("平台已终态但 VCS Issue 仍 open（状态漂移）；"
                          "可用 a2a handoff force=true 立即重发，或先 grape issues "
                          "resume / reopen 恢复平台状态后重试。"),
    "platform_open_vcs_closed": ("平台仍 open 但 VCS Issue 已 closed；"
                                 "VCS 为权威，交办会被拒绝，请先确认 Issue 是否已关闭。"),
    "unknown": "VCS 状态不可读取，无法完成一致性校验；本次按 fail-open 处理。",
}


def check_issue_state_consistency(repo_key: str, issue_number,
                                  state_reader=None) -> dict:
    """Issue #5990：只读平台/VCS 状态一致性校验（无写副作用）。

    输出平台 ``status``/``stage`` 与 VCS ``state`` 对照、``drift`` 判定、
    ``recoverable`` 与可执行 ``guidance``，供调用方在交办前预检或排障。
    """
    lifecycle = check_issue_lifecycle(repo_key, issue_number, state_reader)
    platform_status = str(lifecycle.get("platform_status") or "")
    vcs_state = str(lifecycle.get("vcs_state") or "unknown")
    drift = bool(lifecycle.get("drift"))
    platform_closed = bool(lifecycle.get("platform_closed"))
    code = str(lifecycle.get("code") or "")

    if not (repo_key and issue_number):
        verdict = "unknown"
    elif vcs_state == "unknown":
        verdict = "unknown"
    elif drift:
        verdict = "drift_recoverable"
    elif platform_closed and vcs_state == "closed":
        verdict = "consistent_closed"
    elif not platform_closed and vcs_state == "closed":
        verdict = "platform_open_vcs_closed"
    else:
        verdict = "consistent_open"

    return {
        "platform_status": platform_status,
        "platform_stage": str(lifecycle.get("stage") or ""),
        "vcs_state": vcs_state,
        # Issue #6181：别名/新增字段，调用方仅凭错误体即可判定忽略/人工重开。
        "gitcode_state": vcs_state,
        "terminal_type": str(lifecycle.get("terminal_type") or ""),
        "platform_closed": platform_closed,
        "vcs_closed": vcs_state == "closed",
        "drift": drift,
        "recoverable": bool(lifecycle.get("recoverable")),
        "recovery_action": str(lifecycle.get("recovery_action") or "none"),
        "ignorable": bool(lifecycle.get("ignorable")),
        "ignore_code": str(lifecycle.get("ignore_code") or ""),
        "consistent": verdict in ("consistent_open", "consistent_closed"),
        "verdict": verdict,
        "lifecycle_code": code,
        "guidance": _STATE_CONSISTENCY_GUIDANCE.get(verdict, ""),
    }


# ---------------------------------------------------------------------------
# Issue #5260：closed Issue 的显式后续语义放行（口径 A）与结构化替代指引（口径 B）
# ---------------------------------------------------------------------------

# 放行事件在 payload 里的豁免标记：排队 drain / 派发入口据此跳过终态守卫，
# 不再对「显式后续语义」的合法交办二次短路。
A2A_CLOSED_FOLLOWUP_PAYLOAD_KEY = "_closed_followup"

# 可判定的显式后续语义标记（大小写不敏感，含中英文）。命中任一即视为
# 「调用方明确声明本次是合并后仍需继续的后续交办」，允许对 closed Issue 派发。
# 命名对齐既有契约：_closed_followup 只是 payload 内部标记，不属于对外字段。
A2A_FOLLOWUP_CONTEXT_MARKERS = (
    "followup", "follow-up", "follow_up",
    "post-merge", "post_merge", "after merge", "after-merge", "aftermerge",
    "reopen", "re-open",
    "re-review", "rereview", "re-review", "recheck", "re-check",
    "复审", "复核", "重新审查", "重新复核", "重新打开", "后续交办",
    "后续 PR", "后续pr", "链式", "qa review", "qa 审查",
)


def detect_followup_semantics(context="", force=False) -> str:
    """返回显式后续语义来源：``""``（无）/ ``force`` / ``context:<marker>``。

    Issue #5260 口径 A：closed Issue 只有携带显式后续语义时才放行派发，
    避免对已关闭 Issue 的重复派发被 ``force`` 之外的自然语言误触发。
    """
    if force:
        return "force"
    text = str(context or "").strip().lower()
    if not text:
        return ""
    for marker in A2A_FOLLOWUP_CONTEXT_MARKERS:
        if marker in text:
            return f"context:{marker}"
    return ""


def has_followup_semantics(context="", force=False) -> bool:
    """是否携带显式后续语义（``force=true`` 或 context 含后续标记）。"""
    return bool(detect_followup_semantics(context, force=force))


def should_allow_closed_dispatch(closed: bool, context="", force=False) -> tuple:
    """closed 门禁组合判定：``(allow: bool, followup_source: str)``。

    ``allow`` 仅在「Issue 已关闭」且「携带显式后续语义」时为 True；未关闭一律
    返回 False（交给既有门禁继续判定）。调用方据此把门禁从「一律拒绝」放宽为
    「显式后续语义放行、其余仍拒绝」。
    """
    if not closed:
        return False, ""
    source = detect_followup_semantics(context, force=force)
    return bool(source), source


def closed_issue_alternatives(repository: str = "", issue_number="",
                              agent: str = "", pr_number="") -> list:
    """口径 B：closed Issue 结构化拒绝附带的**可执行替代**清单。

    覆盖 reopen 指引、显式后续语义重试（口径 A）、force 强制派发与 PR 级交办
    入口，调用方（CLI / Agent）可直接照做，不再只有 ``issue_closed`` 字符串。
    """
    repo = str(repository or "<owner/repo>").strip() or "<owner/repo>"
    num = str(issue_number if issue_number not in (None, "") else "<N>").strip()
    target = str(agent or "qa").strip() or "qa"
    pr = str(pr_number if pr_number not in (None, "") else "<PR>").strip()
    return [
        {
            "kind": "followup",
            "action": "retry_with_followup_context",
            "description": ("在 payload.context 写明后续语义（如「复审」/「重新审查」/"
                            "followup）后重试，服务端将按口径 A 放行派发"),
            "command": (
                "grape a2a handoff --json '{\"agent\":\"%s\",\"payload\":"
                "{\"repository\":\"%s\",\"issue_number\":\"%s\",\"pr_number\":\"%s\","
                "\"context\":\"后续复审：<说明>\"}}'" % (target, repo, num, pr)),
        },
        {
            "kind": "force",
            "action": "retry_with_force",
            "description": "显式 force=true 强制派发（知悉 Issue 已关闭仍要交办）",
            "command": (
                "grape a2a handoff --json '{\"agent\":\"%s\",\"force\":true,\"payload\":"
                "{\"repository\":\"%s\",\"issue_number\":\"%s\",\"pr_number\":\"%s\","
                "\"context\":\"合并后后续处理\"}}'" % (target, repo, num, pr)),
        },
        {
            "kind": "reopen",
            "action": "reopen_issue",
            "description": "先重新打开 Issue（state=open）后再发起交办",
            "command": (
                "grape git-repo issues update --owner %s --repo %s --number %s "
                "--json '{\"state\":\"open\"}'" % (
                    repo.split("/", 1)[0] if "/" in repo else "<owner>",
                    repo.split("/", 1)[1] if "/" in repo else "<repo>", num)),
        },
        {
            "kind": "pr_level",
            "action": "handoff_via_pr_event",
            "description": ("改用 PR 级交办入口（PR 评论触发 PR 订阅可见性，"
                            "不经 Issue 状态门禁）"),
            "command": (
                "grape git-repo pulls comments create --owner %s --repo %s "
                "--number %s --json '{\"body\":\"[followup] 请复审合并后改动\"}'" % (
                    repo.split("/", 1)[0] if "/" in repo else "<owner>",
                    repo.split("/", 1)[1] if "/" in repo else "<repo>", pr)),
        },
    ]


# Issue #6521：复核类交办的目标 Agent。复核的对象是 PR 而非 Issue，Issue 关闭
# 不改变关联 PR 仍待审查的事实，故仅对复核角色放行「closed Issue + PR open」。
A2A_REVIEW_AGENTS = ("qa",)

_PR_OPEN_STATES = frozenset({"open", "opened", "active"})
_PR_CLOSED_STATES = frozenset({"closed"})
_PR_MERGED_STATES = frozenset({"merged"})


def _pr_lifecycle_state(pr: dict) -> str:
    """VCS PR 原始 dict → 归一化生命周期 ``open`` / ``merged`` / ``closed`` / ``unknown``。

    合并优先于关闭：GitHub/GitLab 合并后 state 常为 closed，必须靠 merged/merged_at
    区分「已合并」与「已关闭未合并」。只有明确 open 才返回 open。
    """
    if not isinstance(pr, dict):
        return "unknown"
    if pr.get("merged") is True or pr.get("merged_at"):
        return "merged"
    state = str(pr.get("state") or pr.get("status") or "").strip().lower()
    if state in _PR_MERGED_STATES:
        return "merged"
    if state in _PR_OPEN_STATES:
        return "open"
    if state in _PR_CLOSED_STATES:
        return "closed"
    return "unknown"


def check_associated_pr_reviewable(repo_key: str, pr_number, pr_reader=None) -> dict:
    """判定关联 PR 是否仍可复核（处于 open）。

    返回 ``{"reviewable": bool, "state": str, "reason": str}``。``pr_reader`` 供测试/
    离线注入，签名 ``(repo_key, pr_number) -> pr dict``。读取失败或无法确认时
    ``reviewable=False``——不能在 VCS 抖动时把「未知」当成「有效」而放行派发。
    """
    out = {"reviewable": False, "state": "unknown", "reason": ""}
    if not repo_key:
        out["reason"] = "no_repo_key"
        return out
    try:
        pr_num = int(str(pr_number or "").strip().lstrip("#"))
    except (TypeError, ValueError):
        out["reason"] = "invalid_pr_number"
        return out
    if pr_num <= 0:
        out["reason"] = "invalid_pr_number"
        return out
    try:
        if pr_reader is not None:
            pr = pr_reader(repo_key, pr_num)
        else:
            from src.domains.runtime.issues_center import _pr_vcs_client
            client = _pr_vcs_client(repo_key)
            if client is None:
                out["reason"] = "no_client"
                return out
            pr = client.get_pr(pr_num)
    except Exception as exc:  # noqa: BLE001 - 读取失败不放行
        log.warning(f"a2a closed gate: associated PR read failed "
                    f"{repo_key}/#{pr_num}: {exc}")
        out["reason"] = f"pr_query_failed: {exc}"
        return out
    if isinstance(pr, dict) and pr.get("error"):
        out["reason"] = f"pr_query_failed: {str(pr.get('error'))[:150]}"
        return out
    state = _pr_lifecycle_state(pr)
    out["state"] = state
    out["reviewable"] = state == "open"
    if not out["reviewable"]:
        out["reason"] = f"pr_{state}"
    return out


# ---------------------------------------------------------------------------
# Issue #6540：QA 同 head 复审的「仅评论/登记类整改」豁免与 force 指引
# ---------------------------------------------------------------------------

# 「仅评论/登记类整改」的显式复合标记（大小写不敏感，中英文）。命中即视为本次
# 是 head 未变、无代码改动的回推复审，可豁免同 head 判重。只收「整改」语义的
# 复合词，不收裸「评论类/登记类/仅评论」——否则「复审 PR 评论类问题」「检查
# 登记类功能」这类普通复审会被误判成整改，整体削弱同 head 幂等。也不收
# 「号码登记/号段预留/号段登记」等功能名词：它们是业务对象名称，不是整改声明。
A2A_COMMENT_ONLY_RECTIFICATION_MARKERS = (
    "comment-only", "comment only", "comments only", "comments-only",
    "comment_only", "comment only rectification", "comment_only_rectification",
    "registration-only", "registration only", "register-only", "register only",
    "registration_only", "registration-only rectification",
    "评论类整改", "评论性整改", "仅评论整改", "只评论整改", "纯评论整改",
    "仅评论类整改", "登记类整改", "仅登记整改", "只登记整改", "纯登记整改",
    "仅登记类整改",
)
# 裸「仅/只/纯 + 评论|登记」限定词：必须与整改语义同时出现才豁免，避免
# 「评论类问题」「登记类功能」这类普通复审描述单独触发。
A2A_RECTIFICATION_ONLY_QUALIFIERS = (
    "仅评论", "只评论", "纯评论", "评论类",
    "仅登记", "只登记", "纯登记", "登记类",
)
A2A_RECTIFICATION_SEMANTICS = (
    "整改", "rectification",
)
# 「未改代码」语义与 qa_verdict_dispatch_guard 的工序判据共用同一正则
# （src.api.pipeline_constants.NO_CODE_CHANGE_RE），避免字面量清单与正则漂移。
A2A_NO_CODE_CHANGE_RE = NO_CODE_CHANGE_RE


def detect_comment_only_rectification(payload=None) -> str:
    """Issue #6540：识别「head 未变时仅评论/登记类整改」的回推复审意图。

    返回非空来源串 = 命中豁免（仅评论/登记类整改、无代码改动）；空串 = 未命中。
    普通「复审」语义不足以豁免：只有显式「仅评论/登记类整改」复合词、裸限定词
    与整改语义同现、或「未改代码」与 followup 语义同现才生效，避免把真实重复
    审查一并放行而整体削弱幂等。``force`` 走既有 force 旁路，不在此计入。

    逐字段判定，不跨字段拼接：整改声明必须由同一字段内的语义组合而成，否则
    ``context`` 的「登记类」与 ``message`` 的「整改」会拼出一条本不存在的整改
    声明，把真实重复审查放行。
    """
    _payload = payload if isinstance(payload, dict) else {}
    for key in ("context", "message", "summary", "description",
                "rectification_kind"):
        value = str(_payload.get(key) or "").strip().lower()
        if not value:
            continue
        for marker in A2A_COMMENT_ONLY_RECTIFICATION_MARKERS:
            if marker in value:
                return f"{key}:{marker}"
        if (any(m in value for m in A2A_RECTIFICATION_ONLY_QUALIFIERS)
                and any(m in value for m in A2A_RECTIFICATION_SEMANTICS)):
            return f"{key}:qualifier+rectify"
        if A2A_NO_CODE_CHANGE_RE.search(value) and has_followup_semantics(value):
            return f"{key}:no_code_change+followup"
    return ""
