"""Issue #6563：a2a_event 的身份契约——``source_agent`` 标识移交来源，``target_agent`` 标识交办目标。

防重复交办等消费方据 ``payload.target_agent`` 判「是否已交办到某阶段」，
据 ``payload.source_agent`` 追溯移交来源。写入侧统一补写身份键，
读取侧对缺字段的事件按 ``agent_type`` 兜底目标，来源不可判定时返回空串。
"""
from __future__ import annotations

from src.kernel.config import log

# ── B2 C5-3: cross-pipeline pending limit — purely env-driven, NO hardcoded default ──
# Threshold sourced from operator-configured env:
#   A2A_CROSS_PIPELINE_PENDING_LIMIT
# When env is unset the guard is NOT active: find_cross_pipeline_pending_a2a
# returns {} (meaning "not configured") and callers skip cross-pipeline blocking.
# This is NOT fail-open: the operator intentionally left this unconfigured;
# production deployments MUST set this env variable
# (see docs/issue-7520/pending-values.md).
#
# Five-source rationale (per B2 Gate 6):
#   1. POSIX/标准: no standard defines cross-pipeline pending event limits
#   2. 仓内计数: no existing同 issue+agent 跨流水线在途事件数 distribution measurement
#   3. 业务: Issue #7520 requires preventing runaway cross-pipeline event flooding
#   4. 类比: typical CI pipeline fan-out ≤20 stages; message queue depth limits ~50-100
#   5. 实测: INSUFFICIENT DATA — no线上同 issue+agent 跨流水线在途事件数分布实测定界
# No hardcoded default: operator tunes per environment after deployment measurement.
import os as _os


def _env_int_opt(name: str) -> int | None:
    """Env int with no hardcoded default — None when env unset or invalid."""
    raw = (_os.environ.get(name) or "").strip()
    if not raw:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return None


_CROSS_PIPELINE_PENDING_LIMIT = _env_int_opt("A2A_CROSS_PIPELINE_PENDING_LIMIT")  # None = disabled


def _text(value) -> str:
    return str(value or "").strip().lower()


def _positive_int(value) -> int:
    try:
        num = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return num if num > 0 else 0


def resolve_source_agent(repo_key: str, source_seq: int = 0) -> str:
    """按源事件 seq 取移交来源 agent（无源事件/读取失败返回空串）。"""
    seq = _positive_int(source_seq)
    if not seq or not repo_key:
        return ""
    try:
        from src.domains.runtime.event_store import find_event_by_seq
        row = find_event_by_seq(repo_key, seq) or {}
    except Exception:
        return ""
    return _text(row.get("agent_type"))


def annotate_a2a_identity(payload, target_agent, *, repo_key: str = "",
                          source_agent: str = "", source_seq: int = 0) -> dict:
    """返回补齐 ``source_agent``/``target_agent`` 的 payload 副本。

    来源优先级：显式入参 > payload.source_agent > 源事件（source_seq/ref_seq）的
    agent_type > 空串。目标恒等于本次派发的目标 agent（即 ``agent_type``）。
    """
    data = dict(payload) if isinstance(payload, dict) else {}
    target = _text(target_agent or data.get("target_agent"))
    source = _text(source_agent or data.get("source_agent"))
    if not source:
        source = resolve_source_agent(
            repo_key,
            _positive_int(source_seq or data.get("source_seq")
                          or data.get("ref_seq")))
    data["source_agent"] = source
    data["target_agent"] = target
    return data


def read_a2a_identity(payload, agent_type) -> tuple[str, str]:
    """读取侧口径：返回 ``(source_agent, target_agent)``。

    历史事件缺字段时以 ``agent_type`` 作为交办目标（写入侧恒维护
    target_agent==agent_type），来源不可判定时返回空串而非报错。
    """
    data = payload if isinstance(payload, dict) else {}
    target = _text(data.get("target_agent") or agent_type)
    source = _text(data.get("source_agent"))
    return source, target


def read_event_identity(repo_key: str, seq: int) -> dict:
    """按 seq 读取事件身份快照（状态/场景/agent/类型），供冲突回执与分类使用。

    读取失败返回 seq/空字段的保守快照，调用方按「非跨流水线」处理。
    """
    _seq = _positive_int(seq)
    out = {"seq": _seq, "state": "", "scene_id": "", "agent": "",
           "event_type": "", "issue_id": "", "created_at": ""}
    if not repo_key or not _seq:
        return out
    try:
        from src.domains.runtime.event_store import find_event_by_seq
        row = find_event_by_seq(repo_key, _seq) or {}
    except Exception as _e:
        log.warning(f"a2a_event_identity: read event failed seq={_seq}: {_e}")
        return out
    if not isinstance(row, dict) or not row:
        return out
    out.update({
        "seq": _positive_int(row.get("seq")) or _seq,
        "state": str(row.get("status") or ""),
        "scene_id": str(row.get("scene_id") or ""),
        "agent": str(row.get("agent_type") or ""),
        "event_type": str(row.get("event_type") or ""),
        "issue_id": str(row.get("issue_id") or ""),
        "created_at": str(row.get("created_at") or ""),
    })
    return out


def is_cross_pipeline_pending(existing_scene_id, target_scene_id) -> bool:
    """前序非终态事件是否来自另一条流水线（两侧场景均已知且不同）。"""
    _existing = str(existing_scene_id or "").strip()
    _target = str(target_scene_id or "").strip()
    return bool(_existing and _target and _existing != _target)


def list_pending_a2a_events(repo_key: str, issue_id: str, agent_type: str = "",
                            *, statuses=None,
                            scene_id: str = "", include_unscoped_scene: bool = False,
                            exclude_scene_id: str = "", exclude_seq: int = 0,
                            limit: int | None = 0, descending: bool = False,
                            with_payload: bool = False,
                            raise_errors: bool = False) -> list[dict]:
    """同 issue（可含 agent）未终态 a2a_event 行，按 seq 排序（默认升序）。

    scene_id 指定时收窄到该场景（include_unscoped_scene=True 兼收历史无场景行）；
    exclude_scene_id 仅取其它已知场景行，供跨流水线前序查询复用。
    """
    if statuses is None:
        from src.domains.runtime.event_store import INFLIGHT_ISSUE_NODE_STATUSES
        statuses = INFLIGHT_ISSUE_NODE_STATUSES
    _statuses = tuple(statuses or ())
    if not repo_key or not issue_id or not _statuses:
        return []
    _cols = "seq, status, scene_id, agent_type, event_type, created_at"
    if with_payload:
        _cols += ", payload"
    _sql = (f"SELECT {_cols} FROM events WHERE repo_key=? AND issue_id=? "
            "AND event_type='a2a_event' "
            f"AND status IN ({','.join('?' for _ in _statuses)})")
    _params = [repo_key, issue_id, *_statuses]
    if agent_type:
        _sql += " AND agent_type=?"
        _params.append(agent_type)
    _scene = str(scene_id or "").strip()
    if _scene:
        if include_unscoped_scene:
            _sql += " AND (scene_id=? OR scene_id IS NULL OR scene_id='')"
        else:
            _sql += " AND scene_id=?"
        _params.append(_scene)
    _exclude_scene = str(exclude_scene_id or "").strip()
    if _exclude_scene:
        _sql += " AND scene_id IS NOT NULL AND scene_id <> '' AND scene_id <> ?"
        _params.append(_exclude_scene)
    try:
        _exclude = int(exclude_seq or 0)
    except (TypeError, ValueError):
        _exclude = 0
    if _exclude > 0:
        _sql += " AND seq <> ?"
        _params.append(_exclude)
    _sql += " ORDER BY seq DESC" if descending else " ORDER BY seq ASC"
    if limit:
        _sql += " LIMIT ?"
        _params.append(int(limit))
    try:
        from src.kernel.db_registry import cursor_for
        with cursor_for("runtime") as c:
            c.execute(_sql, tuple(_params))
            rows = c.fetchall() or []
    except Exception as _e:
        if raise_errors:
            raise
        log.warning(f"a2a_event_identity: pending query failed "
                    f"repo={repo_key} issue={issue_id} agent={agent_type}: {_e}")
        return []
    out = []
    for row in rows:
        _seq = _positive_int(row[0])
        if not _seq:
            continue
        item = {"seq": _seq, "state": str(row[1] or ""),
                "scene_id": str(row[2] or ""), "agent": str(row[3] or ""),
                "event_type": str(row[4] or ""),
                "created_at": str(row[5] or "")}
        if with_payload:
            item["payload"] = row[6] if len(row) > 6 else ""
        out.append(item)
    return out


def find_cross_pipeline_pending_a2a(repo_key: str, issue_id: str, agent_type: str,
                                    target_scene_id: str,
                                    exclude_seq: int = 0) -> dict:
    """最近一条其它流水线未终态前序 a2a 事件，附全量 blocking_seqs 阻塞集。

    Returns {} when the guard is not configured (env unset) — callers skip
    cross-pipeline blocking. This is NOT fail-open: the operator intentionally
    left A2A_CROSS_PIPELINE_PENDING_LIMIT unconfigured.
    """
    if _CROSS_PIPELINE_PENDING_LIMIT is None:
        log.info("a2a_event_identity: cross-pipeline limit not configured "
                 "(A2A_CROSS_PIPELINE_PENDING_LIMIT env unset), skipping")
        return {}
    _target = str(target_scene_id or "").strip()
    if not (_target and repo_key and agent_type):
        return {}
    rows = list_pending_a2a_events(
        repo_key, issue_id, agent_type, exclude_scene_id=_target,
        exclude_seq=exclude_seq, limit=_CROSS_PIPELINE_PENDING_LIMIT,
        descending=True)
    if not rows:
        return {}
    _newest = dict(rows[0])
    _newest["blocking_seqs"] = sorted(r["seq"] for r in rows)
    return _newest
