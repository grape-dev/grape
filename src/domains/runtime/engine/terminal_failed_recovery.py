"""Issue #6860：failed 终态需求收到普通评论时的分型与自动恢复。

``event_pipeline`` 终态守卫此前把 ``cancelled`` 与 ``failed`` 合流：两者都只是把评论
压进待补投队列。``cancelled`` 是用户主动叫停，压住正确；``failed`` 是平台/环境侧执行
失败，用户追一句评论正是最合理的重试信号。本模块只读 ``events.failure_info`` 做分型，
复用 ``issue_resume_core`` 恢复（置 processing → 从失败节点重派 → 补投待处理消息），
业务侧失败则落人工并在原 Issue 给出可见提示，不自动重派。

``cancelled``、bot 评论与任务级重试策略都不在本模块范围内（caller 已先行过滤）。
"""
from __future__ import annotations

import json
import time

from src.api.session_store import get_issue_status
from src.domains.runtime.agents.failure_info import (
    PLATFORM_ERROR_TYPES,
    PLATFORM_ROOT_CAUSES,
    classify_root_cause,
    parse_failure_info,
)
from src.domains.runtime.engine.result_validity import (
    RESULT_VALIDITY_CODES,
    ZERO_DELIVERY_CATEGORIES,
)
from src.domains.runtime.engine.transient_retry import failure_hints
from src.kernel.config import log
from src.kernel.issue_ident import card_ident_number
from src.kernel.owner_db import db_pair

AUTO_RESUME_REASON = "issue_terminal_auto_resume"
MANUAL_NOTICE_REASON = "issue_terminal_manual_notice"

# B2: 分页 / 并发命名常量——五源注释 + env 覆盖。
# _RECORDS_LIMIT=100 与项目内 limit=100 众数对齐（仓内同类先例 69 处，五源：
#   events_view.py:436, alerts.py:1906, observability.py:352,
#   dashboard.py:1168, runtime_remote.py:112）。
# _NOTICE_DEDUP_LIMIT=50 与项目内 limit=50 众数对齐（仓内同类先例 119 处，五源：
#   db_queue.py:130, config_clock.py:57, ports.py:52,
#   due_scan.py:110, runtime_remote.py:21）——人工提示只需近期去重。
import os as _os
_LEDGER_PAGE_SIZE = int(_os.environ.get("GRAPE_LEDGER_PAGE_SIZE", "100") or "100")
_NOTICE_DEDUP_LIMIT = int(_os.environ.get("GRAPE_LEDGER_NOTICE_LIMIT", "50") or "50")

# 同需求 + 同失败节点 10 分钟内只自动恢复一次；窗口内后续评论合并进同一批待补投。
DEBOUNCE_SECONDS = 600
# 每单每 24h 自动恢复上限；超限落人工（#6860 Spec 防抖与上限）。
DAILY_CAP = 2
DAY_SECONDS = 24 * 3600

# classify_root_cause() 的平台/环境侧根因。``engine`` 默认桶过于笼统，需额外正向
# 证据（结构化可重试标记或引擎/进程失败类型）才自动恢复，避免业务侧失败误重跑。
_ROOT_LABELS = {
    "timeout": "执行超时",
    "dispatch": "派发阶段失败",
    "workspace": "工作区准备失败",
    "repo_state": "仓库状态故障",
    "delivery": "交付阶段失败",
    "engine": "引擎执行失败",
    "engine_death": "引擎进程退出",
    "worker_death": "执行机失联",
    "no_progress_heartbeat_alive": "引擎无有效进展",
}


def _variants(issue_ref) -> tuple:
    num = card_ident_number(issue_ref)
    if not num:
        return ()
    return tuple(dict.fromkeys([f"#{num}", str(num)]))


def _now() -> float:
    return time.time()


def _read_records(repo_key: str, issue_ref, reason: str, limit: int = _LEDGER_PAGE_SIZE) -> list:
    """读本单审计行里的自动恢复 / 人工提示台账（detail 带 epoch 秒，跨库安全）。"""
    variants = _variants(issue_ref)
    if not repo_key or not variants:
        return []
    _ph = ",".join("?" for _ in variants)
    out = []
    try:
        db, db_lock = db_pair("runtime")
        with db_lock:
            c = db.cursor()
            c.execute(
                f"SELECT detail FROM event_skipped WHERE repo_key=? "
                f"AND issue_id IN ({_ph}) AND reason=? ORDER BY id DESC LIMIT ?",
                (repo_key, *variants, reason, limit))
            rows = c.fetchall()
        for (detail,) in rows:
            try:
                rec = json.loads(detail or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("ts"):
                out.append(rec)
    except Exception as e:
        log.warning(f"terminal failed recovery: read records failed {repo_key}: {e}")
        return []
    return out


def _record(repo_key: str, issue_ref, reason: str, detail: dict) -> None:
    from src.domains.runtime.event_store import append_skipped_event
    try:
        append_skipped_event(repo_key, "issue_comment", reason,
                             detail=json.dumps(detail, ensure_ascii=False),
                             issue_id=f"#{card_ident_number(issue_ref)}")
    except Exception as e:
        log.warning(f"terminal failed recovery: record {reason} failed {repo_key}: {e}")


def classify_failed_issue(failure_info) -> dict:
    """按 ``events.failure_info`` 把 failed 需求分为可重试 / 业务侧（需人工）。

    返回 ``{"retryable", "root_cause", "error_type", "reason", "label"}``。空/无法分型
    一律按业务侧处理（保守，落人工）：没有证据时自动重跑只会白烧一轮引擎。
    """
    data = parse_failure_info(failure_info) if failure_info else {}
    if not data:
        return {"retryable": False, "root_cause": "", "error_type": "",
                "reason": "no_failure_info", "label": "缺少失败分型信息"}
    _code = str(data.get("error_code") or "")
    _etype = str(data.get("error_type") or "")
    _cat = str(data.get("failure_category") or "")
    if _code in RESULT_VALIDITY_CODES or _cat in ZERO_DELIVERY_CATEGORIES:
        return {"retryable": False, "root_cause": "", "error_type": _etype,
                "reason": "business_result", "label": "任务已跑完但结果不合格"}
    _root = classify_root_cause(data)
    _phase = str(data.get("phase") or "")
    _error_class = str(data.get("error_class") or "")
    _hints = failure_hints(_error_class) if _error_class else {}
    _positive = bool(
        data.get("retryable") is True
        or _hints.get("retryable") is True
        or _etype in PLATFORM_ERROR_TYPES
        or _phase in ("timeout", "dispatch", "workspace", "recover", "stalled"))
    if _root in PLATFORM_ROOT_CAUSES or (_root == "engine" and _positive):
        return {"retryable": True, "root_cause": _root, "error_type": _etype,
                "reason": "retryable", "label": _ROOT_LABELS.get(_root, "平台/环境侧失败")}
    return {"retryable": False, "root_cause": _root, "error_type": _etype,
            "reason": "unclassified", "label": _ROOT_LABELS.get(_root, "失败原因无法归类")}


def _comment_identity(repo_key: str, issue_ref):
    try:
        from src.domains.mgmt.public import get_repo_token_with_refresh
        from src.kernel.repo_key import from_repo_key
        token = get_repo_token_with_refresh(repo_key) or ""
        repository = from_repo_key(repo_key) or ""
        if not token or not repository:
            return None
        return {"token": token, "repository": repository,
                "number": str(card_ident_number(issue_ref))}
    except Exception as e:
        log.warning(f"terminal failed recovery: identity resolve failed {repo_key}: {e}")
        return None


def _notify(repo_key: str, issue_ref, body: str) -> bool:
    ident = _comment_identity(repo_key, issue_ref)
    if not ident:
        return False
    try:
        from src.domains.runtime.pipeline.event_pipeline import (
            post_issue_comment_ledgered,
        )
        return bool(post_issue_comment_ledgered(
            ident["repository"], ident["number"], body, ident["token"],
            repo_key=repo_key))
    except Exception as e:
        log.warning(f"terminal failed recovery: notify failed {repo_key}/{issue_ref}: {e}")
        return False


def _pending_count(repo_key: str, issue_ref) -> int | None:
    """待补投评论数；读取失败返回 None（区别于真实 0），调用方据此显示"未知"。"""
    try:
        from src.domains.runtime.engine.terminal_replay import (
            list_pending_terminal_comments,
        )
        return len(list_pending_terminal_comments(repo_key, issue_ref))
    except Exception as e:
        log.warning(f"terminal failed recovery: _pending_count read failed "
                    f"{repo_key}/{issue_ref}: {e}")
        return None


def _manual(repo_key: str, issue_ref, triage: dict, *, failed_event: dict,
            capped: bool = False) -> dict:
    """业务侧/无法分型/超上限：不重派，回一条可见提示（同失败事件 10 分钟内只提示一次）。"""
    _seq = int((failed_event or {}).get("seq") or 0)
    _now_ts = _now()
    for rec in _read_records(repo_key, issue_ref, MANUAL_NOTICE_REASON, limit=_NOTICE_DEDUP_LIMIT):
        _age = _now_ts - float(rec.get("ts") or 0)
        _same = int(rec.get("failed_event_seq") or 0) == _seq
        if _same and 0 <= _age < DEBOUNCE_SECONDS:
            return {"action": "manual_notified", "triage": triage}
    pending = _pending_count(repo_key, issue_ref)
    _pending_label = "未知" if pending is None else str(pending)
    if capped:
        head = (f"该需求已失败，24 小时内自动恢复已达 {DAILY_CAP} 次上限，"
                f"需人工确认后恢复（`/resume`）。")
    else:
        head = "该需求已失败，需人工确认后恢复（`/resume`）。"
    body = (f"{head}\n\n失败分型：{triage.get('label') or '未知'}。"
            f"当前有 {_pending_label} 条评论待恢复后补投。")
    _record(repo_key, issue_ref, MANUAL_NOTICE_REASON,
            {"ts": _now(), "failed_event_seq": _seq,
             "failed_node": (failed_event or {}).get("failed_node") or "",
             "capped": bool(capped), "pending": pending})
    _notify(repo_key, issue_ref, body)
    return {"action": "manual", "triage": triage, "pending": pending}


def recover_failed_issue_from_comment(repo_key: str, issue_ref, *,
                                      failed_event: dict | None = None) -> dict:
    """failed 需求收到非 bot 普通评论时的入口：分型 → 防抖/上限 → 恢复或落人工。

    调用顺序由 ``event_pipeline`` 终态守卫保证：评论已先落待补投台账，这里恢复时
    ``issue_resume_core`` 再按 seq 一并补投。``cancelled`` 不进入本函数。
    """
    out = {"action": "none", "triage": {}, "dispatch": "", "resume_stage": "",
           "replayed": 0, "attempt": 0}
    num = card_ident_number(issue_ref)
    if not repo_key or not num:
        return out
    if str(get_issue_status(repo_key, f"#{num}") or "") != "failed":
        out["action"] = "not_failed"
        return out
    if failed_event is None:
        from src.domains.runtime.event_store import latest_failed_event_for_issue
        failed_event = latest_failed_event_for_issue(repo_key, f"#{num}") or {}
    triage = classify_failed_issue((failed_event or {}).get("failure_info"))
    out["triage"] = triage
    if not triage.get("retryable"):
        out.update(_manual(repo_key, issue_ref, triage, failed_event=failed_event))
        return out

    _failed_agent = str((failed_event or {}).get("failed_node")
                        or (failed_event or {}).get("agent_type") or "")
    _node = _failed_agent or "?"
    _now_ts = _now()
    _records = _read_records(repo_key, issue_ref, AUTO_RESUME_REASON)
    _recent = [r for r in _records
               if str(r.get("failed_node") or "") == _node
               and 0 <= (_now_ts - float(r.get("ts") or 0)) < DEBOUNCE_SECONDS]
    if _recent:
        out["action"] = "debounced"
        log.info(f"terminal failed recovery: debounced {repo_key}/#{num} node={_node}")
        return out
    _day = [r for r in _records
            if 0 <= (_now_ts - float(r.get("ts") or 0)) < DAY_SECONDS]
    if len(_day) >= DAILY_CAP:
        out.update(_manual(repo_key, issue_ref, triage,
                           failed_event=failed_event, capped=True))
        return out

    from src.domains.runtime.issue_resume import issue_resume_core
    _res = issue_resume_core(repo_key, num, resume_stage=_failed_agent)
    out["dispatch"] = _res.get("dispatch") or ""
    out["resume_stage"] = _res.get("resume_stage") or ""
    out["replayed"] = int(_res.get("replayed") or 0)
    if not _res.get("affected"):
        out["action"] = "resume_noop"
        return out
    _attempt = len(_day) + 1
    out["action"] = "resumed"
    out["attempt"] = _attempt
    _record(repo_key, issue_ref, AUTO_RESUME_REASON,
            {"ts": _now_ts, "failed_node": _node,
             "failed_event_seq": int((failed_event or {}).get("seq") or 0),
             "attempt": _attempt, "resume_stage": out["resume_stage"],
             "dispatch": out["dispatch"], "replayed": out["replayed"]})
    _dispatch = "已重派到节点 " + (out["resume_stage"] or "-")
    if out["dispatch"] == "failed":
        _dispatch = "重派节点 " + (out["resume_stage"] or "-") + " 失败，需人工确认"
    body = (
        f"该需求上次失败属平台/环境侧（{triage.get('label')}），"
        f"已按你的评论自动恢复：第 {_attempt} 次自动重试，{_dispatch}；"
        f"待处理评论已一并补投 {out['replayed']} 条。")
    _notify(repo_key, issue_ref, body)
    log.info(f"terminal failed recovery: auto resumed {repo_key}/#{num} "
             f"attempt={_attempt} stage={out['resume_stage']} "
             f"dispatch={out['dispatch']} replayed={out['replayed']}")
    return out