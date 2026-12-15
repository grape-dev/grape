from __future__ import annotations

import logging

log = logging.getLogger(__name__)

_TERMINAL_STATUSES = ("completed", "failed", "cancelled")


def should_notify_for_cycle(prior_terminal_statuses) -> bool:
    last = ""
    for st in prior_terminal_statuses or []:
        st = str(st or "").strip()
        if st in _TERMINAL_STATUSES:
            last = st
    return last != "failed"


def load_prior_terminal_statuses(repo_key: str, issue_id: str, agent_type: str, seq: int) -> list:
    if not repo_key or not issue_id or not agent_type:
        return []
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT status FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND seq<? AND status IN ('completed','failed','cancelled') ORDER BY seq ASC",
                (repo_key, issue_id, agent_type, int(seq or 0)))
            return [(r[0] or "") for r in c.fetchall()]
    except Exception as e:
        log.warning(f"[2432] load prior terminal statuses failed seq={seq}: {e}")
        return []


def _redispatch_after_last_failure(repo_key: str, issue_id: str, agent_type: str,
                                   seq: int) -> bool:
    if not repo_key or not issue_id or not agent_type:
        return False
    from src.api.pipeline_constants import REISSUE_EVENT_PAYLOAD_KEY
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT seq, status FROM events WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND seq<? ORDER BY seq ASC",
                (repo_key, issue_id, agent_type, int(seq or 0)))
            last_failed = 0
            for r in c.fetchall():
                if str(r[1] or "") == "failed":
                    last_failed = int(r[0] or 0)
            if not last_failed:
                return False
            c.execute(
                "SELECT 1 FROM events WHERE repo_key=? AND issue_id=? AND agent_type=? "
                "AND seq>? AND seq<? AND payload LIKE ? LIMIT 1",
                (repo_key, issue_id, agent_type, last_failed, int(seq or 0),
                 f'%"{REISSUE_EVENT_PAYLOAD_KEY}"%'))
            return c.fetchone() is not None
    except Exception as e:
        log.warning(f"[2432] redispatch probe failed seq={seq}: {e}")
        return False


def _issue_number(issue_id: str) -> int:
    _s = str(issue_id or "").strip().lstrip("#")
    return int(_s) if _s.isdigit() else 0


def _issue_title(repo_key: str, issue_number: int) -> str:
    if not repo_key or not issue_number:
        return ""
    from src.kernel.owner_db import db_pair
    db, db_lock = db_pair("runtime")
    try:
        with db_lock:
            c = db.cursor()
            c.execute("SELECT title FROM issue WHERE repo_key=? AND issue_number=? LIMIT 1",
                      (repo_key, issue_number))
            row = c.fetchone()
            return (row[0] or "") if row else ""
    except Exception:
        return ""


def _node_name(agent_type: str) -> str:
    try:
        from src.domains.runtime.pipeline.event_pipeline import get_agent_display_name
        return get_agent_display_name(agent_type) or agent_type
    except Exception:
        return agent_type


_SKILL_MISMATCH_MARKS = ("[skill_mismatch]", "技能物化校验未通过")


def build_failure_text(issue_number: int, title: str, node_name: str,
                       reason: str = "") -> str:
    lines = ["流水线节点执行失败，请及时跟进。", ""]
    if issue_number:
        lines.append(f"Issue：#{issue_number}")
    if title:
        lines.append(f"标题：{title}")
    lines.append(f"失败节点：{node_name or '—'}")
    _reason = str(reason or "").strip()
    if _reason:
        lines.append(f"失败原因：{_reason[:500]}")
    if any(m in _reason for m in _SKILL_MISMATCH_MARKS):
        lines.append("修复指引：补齐 references/SKILL.md 后重传技能，清理残留技能缓存，再重新派发。")
    return "\n".join(lines)


def build_hold_text(issue_number: int, title: str, node_name: str,
                    reason: str = "", detail: str = "") -> str:
    """挂起（不终态化 failed）回执文案：说明为何未判死、需要人工/下游消费产出。"""
    lines = ["流水线节点失败但存在未消费产出，已挂起待处理，未置 failed。", ""]
    if issue_number:
        lines.append(f"Issue：#{issue_number}")
    if title:
        lines.append(f"标题：{title}")
    lines.append(f"失败节点：{node_name or '—'}")
    if reason:
        lines.append(f"挂起原因：{reason}")
    if detail:
        lines.append(f"判据：{detail[:400]}")
    return "\n".join(lines)


def record_terminal_receipt(repo_key: str, issue_id: str, agent_type: str,
                            seq: int = 0, *, kind: str = "failed",
                            reason: str = "", detail: str = "") -> int:
    """failed/挂起终态前的**事件侧可见回执**（Issue #6587 验收③）。

    与 IM 推送并列的兜底通道：即使仓库未绑定 IM 群（``notify_node_failure`` 返回
    未排队），失败/挂起也必须在事件时间线留一条可见回执，消除「只能靠外部巡检
    发现」的静默失败。回执是系统留痕（``runtime_blocked``），不充当执行载体；
    以 ``receipt:<kind>:<issue>:<seq>`` 幂等键去重，重复触发不产生第二条。挂起回执
    的 ``seq`` 固定为 0，故键必须带 issue——否则同仓第二条挂起会撞
    ``(repo_key, idempotency_key)`` 唯一约束而无回执。
    """
    if not repo_key:
        return 0
    issue_number = _issue_number(issue_id)
    node_name = _node_name(agent_type)
    title = _issue_title(repo_key, issue_number)
    if kind == "failed":
        text = build_failure_text(issue_number, title, node_name, reason=reason)
    else:
        text = build_hold_text(issue_number, title, node_name, reason=reason, detail=detail)
    payload = {"receipt_kind": kind, "failed_event_seq": int(seq or 0),
               "reason": str(reason or "")[:300], "detail": str(detail or "")[:300]}
    _idem = f"receipt:{kind}:{issue_number or issue_id or '-'}:{int(seq or 0)}"
    try:
        from src.domains.runtime.engine.stall_observe import record_observability_timeline
        return int(record_observability_timeline(
            repo_key=repo_key, issue_id=issue_id or "", agent_type=agent_type or "",
            event_type="runtime_blocked", summary=text[:500], result=text,
            payload=payload, idempotency_key=_idem,
            status="completed") or 0)
    except Exception as e:  # noqa: BLE001 - 回执失败不阻断终态主链路
        log.warning(f"[6587] terminal receipt failed repo={repo_key} seq={seq}: {e}")
        return 0


def notify_node_failure(repo_key: str, issue_id: str, agent_type: str, seq: int = 0,
                        reason: str = "") -> dict:
    if not repo_key or not agent_type:
        return {"notified": False, "reason": "missing_repo_or_node"}
    issue_number = _issue_number(issue_id)
    if not issue_number:
        return {"notified": False, "reason": "no_issue_number"}
    try:
        prior = load_prior_terminal_statuses(repo_key, issue_id, agent_type, seq)
        if not should_notify_for_cycle(prior):
            if not _redispatch_after_last_failure(repo_key, issue_id, agent_type, seq):
                return {"notified": False, "reason": "duplicate_cycle"}
        node_name = _node_name(agent_type)
        title = _issue_title(repo_key, issue_number)
        text = build_failure_text(issue_number, title, node_name, reason=reason)
        from src.domains.runtime.im.notify import notify_repo_group
        res = notify_repo_group(
            repo_key, "pipeline_failed", text, issue_number=issue_number,
            discriminator=f"{agent_type}:{seq}")
        return {"notified": bool((res or {}).get("queued")), "reason": (res or {}).get("reason", ""),
                "node": node_name}
    except Exception as e:
        log.warning(f"[2432] notify node failure failed repo={repo_key} seq={seq}: {e}")
        return {"notified": False, "reason": "error"}