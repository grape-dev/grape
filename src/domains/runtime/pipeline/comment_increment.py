# -*- coding: utf-8 -*-
"""评论事件派发前的「业务增量」校验（Issue #6072）。

背景
----
下游 Agent 在本 Issue 发评论后，平台把评论当作 ``issue_comment`` 再次广播，
会把已结束的上游阶段重新唤起，但评论本身没有带来任何业务动作（状态/阶段/
结论都没变），形成空转回执链。作者过滤（bot 自身账号）挡掉大部分回执，但
user-token 仓（路径 B）里 Agent 回执可能以托管人身份落库，作者过滤挡不住。

本模块提供派发前的增量校验：只有「评论内容 + Issue 阶段 + Issue 业务状态 +
目标 Agent + 评论作者」这一业务动作指纹发生变化时才视为有增量；与上次已派发的同
(repo, issue, event_type, agent) 事件指纹相同 → 无增量，调用方跳过派发并
落 ``event_skipped(comment_no_increment)``。作者计入指纹是为了避免不同人发相同
文本时互相吞并（Issue #6072 复审）；同一人同内容同阶段/状态仍判无增量，正是要
压制 bot 自身/同一 Agent 的回执回声。

口径
----
- 指纹里的 ``stage``/``status`` 取自 Issue 当前权威状态（``issue_state`` /
  ``issue.status``），阶段或状态一变即认定为新增业务动作，绝不误伤流转。
- 仅在存在历史已派发评论事件时判「无增量」；首次评论、内容变化、阶段变化
  一律放行。
- 历史窗口默认 24h（``GRAPE_COMMENT_INCREMENT_WINDOW_SECONDS`` 可覆盖），
  只扫非 skipped/deduped 的事件行；failed/cancelled/timeout 不算「已派发」，
  失败后重发同内容仍放行（保留重试语义）。
"""
from __future__ import annotations

import hashlib
import os

from src.kernel.config import log

REASON = "comment_no_increment"
# 数值口径（平台待决策清单 / MR !3080 B2 占位法，policy bound 非实测最终值）：
#   DEFAULT_WINDOW_SECONDS=24*3600 <undecided: 需要「同 issue 重复评论」真实
#     间隔分布实测（窗口过长会放过隔天重复，过短会漏挡当天重复）>
#   _SCAN_LIMIT=200 <undecided: 需要 events 表 (repo,issue) 行数分布与 cursor
#     批读 p95 实测定界（硬上限，防 fetchall 长扫描持锁）>
#   _DIGEST_CHARS=16 <undecided: 需要 events 表规模与指纹碰撞实测（16 hex=64bit，
#     事件量级 << 2^32，工作值安全但未定稿）>
# 三者保留 env override，测量数据到位后收敛最终值（见 docs/issue-*/pending-values.md）。
DEFAULT_WINDOW_SECONDS = 24 * 3600


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


_SCAN_LIMIT = _env_int("GRAPE_COMMENT_INCREMENT_SCAN_LIMIT", 200)
_DIGEST_CHARS = _env_int("GRAPE_COMMENT_INCREMENT_DIGEST_CHARS", 16)


def _window_seconds() -> float:
    raw = str(os.environ.get("GRAPE_COMMENT_INCREMENT_WINDOW_SECONDS") or "").strip()
    if not raw:
        return float(DEFAULT_WINDOW_SECONDS)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        log.warning(f"invalid GRAPE_COMMENT_INCREMENT_WINDOW_SECONDS {raw!r}, fallback")
        return float(DEFAULT_WINDOW_SECONDS)
    return val if val > 0 else 0.0


def _note_text(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    _oa = payload.get("object_attributes")
    _oa = _oa if isinstance(_oa, dict) else {}
    _cm = payload.get("comment")
    _cm = _cm if isinstance(_cm, dict) else {}
    return str(_oa.get("note") or _cm.get("body") or payload.get("body") or "")


def _issue_snapshot(repo_key: str, issue_id: str) -> tuple[str, str, bool]:
    """(stage, business_status, snapshot_ready)。

    用 ``get_issue_stage_read`` 区分「确定性无记录」与「权威读口失败」（Issue
    #6072 复审）：读失败时 ``snapshot_ready=False``，调用方据此放行、不判无增量，
    避免瞬时 DB/provider 故障把真实评论静默吞掉；确定性无阶段时 ready 仍为 True
    （空 stage 是可信的快照，可与历史指纹比对）。
    """
    stage = ""
    status = ""
    ready = True
    try:
        from src.api.session_store import (
            get_issue_stage_read, get_issue_status)
        st, read_failed = get_issue_stage_read(repo_key, issue_id)
        st = st or {}
        stage = str(st.get("stage") or "")
        status = str(get_issue_status(repo_key, issue_id) or "")
        ready = not read_failed
    except Exception as e:  # noqa: BLE001 - 快照读失败不阻断派发
        ready = False
        log.warning(f"comment-increment snapshot read failed repo={repo_key} "
                    f"issue={issue_id}: {e}")
    return stage, status, ready


def comment_increment_fingerprint(repo_key: str, issue_id: str, event_type: str,
                                  agent_type: str, payload, actor: str = "") -> dict:
    """构造业务动作指纹（内容 + 阶段 + 状态 + 目标 Agent + 评论作者）。

    ``actor`` 计入指纹：不同人发相同文本属于各自的新业务动作，不能被上一条
    相同文本吞掉（Issue #6072 复审）。同一人同内容同阶段/状态仍判无增量，
    正是要压制 bot 自身/同一 Agent 的回执回声。
    """
    try:
        from src.domains.runtime.event_store import comment_content_fingerprint

        content_hash = comment_content_fingerprint(_note_text(payload))
    except Exception as e:  # noqa: BLE001 - 指纹失败返回空内容哈希（不判无增量）
        log.warning(f"comment-increment content hash failed: {e}")
        content_hash = ""
    stage, status, snapshot_ready = _issue_snapshot(repo_key, issue_id)
    material = "|".join([event_type, agent_type or "", stage, status,
                         str(actor or ""), content_hash])
    digest = hashlib.sha1(material.encode("utf-8")).hexdigest()[:_DIGEST_CHARS]
    return {
        "digest": digest,
        "content_hash": content_hash,
        "stage": stage,
        "status": status,
        "agent_type": agent_type or "",
        "event_type": event_type or "",
        "actor": str(actor or ""),
        "snapshot_ready": snapshot_ready,
    }


def _recent_event_rows(repo_key: str, issue_id: str, event_type: str,
                       agent_type: str, window: float) -> list:
    from src.domains.runtime.event_store import db, db_lock
    from src.kernel.time_utils import db_now_str

    # created_at 在 MySQL 下是本地墙钟（schema_ddl DEFAULT CURRENT_TIMESTAMP），
    # SQLite 下是 UTC 无时区串；cutoff 必须用存储层口径生成，否则时区错位会把
    # 24h 窗口放大到 32h（Issue #1487 反面案例 / Issue #6072 复审）。
    since = db_now_str(-int(round(window)))
    with db_lock:
        c = db.cursor()
        # 有界 LIMIT（_SCAN_LIMIT）按 cursor 迭代读取，避免 fetchall 长扫描持锁
        # （scripts/check_async_blocking.py A7 高精度形态）。
        return [tuple(r) for r in c.execute(
            "SELECT seq, payload FROM events WHERE repo_key=? AND issue_id=? "
            "AND event_type=? AND agent_type=? AND status NOT IN "
            "('skipped','deduped','failed','cancelled','timeout') "
            "AND created_at >= ? ORDER BY seq DESC LIMIT ?",
            (repo_key, issue_id or "#0", event_type, agent_type or "", since,
             _SCAN_LIMIT))]


def last_dispatched_fingerprint(repo_key: str, issue_id: str, event_type: str,
                                agent_type: str) -> dict:
    """最近一次已派发评论事件的业务指纹（无则空 dict）。"""
    window = _window_seconds()
    if window <= 0 or not repo_key or not issue_id:
        return {}
    try:
        rows = _recent_event_rows(repo_key, issue_id, event_type, agent_type, window)
    except Exception as e:  # noqa: BLE001 - 查询失败按无历史（放行）
        log.warning(f"comment-increment history query failed: {e}")
        return {}
    import json

    for _seq, raw in rows:
        try:
            payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        except Exception:
            continue
        meta = (payload or {}).get("_comment_increment")
        if isinstance(meta, dict) and meta.get("digest"):
            return meta
    return {}


def evaluate_comment_increment(repo_key: str, issue_id: str, event_type: str,
                               agent_type: str, payload, actor: str = "") -> dict:
    """上游 Agent 唤起前的增量校验。

    返回 ``{skip, reason, detail, fingerprint}``：
    - ``skip=True`` 表示与上次已派发事件的业务指纹一致（无新增业务动作）；
    - ``fingerprint`` 由调用方写入本次事件 payload，供后续校验对比。
    - ``actor`` 计入指纹（不同人同文本不互相吞并，见 fingerprint 文档）。
    """
    fp = comment_increment_fingerprint(repo_key, issue_id, event_type, agent_type,
                                       payload, actor=actor)
    if not fp.get("content_hash"):
        return {"skip": False, "reason": "", "detail": "", "fingerprint": fp}
    if not fp.get("snapshot_ready", True):
        # Issue #6072 复审：权威读口失败时快照不可信，放行（不判无增量），避免
        # 两次读失败把真实评论误判为 comment_no_increment 静默丢弃。
        return {"skip": False, "reason": "", "detail": "snapshot_unavailable",
                "fingerprint": fp}
    last = last_dispatched_fingerprint(repo_key, issue_id, event_type, agent_type)
    if last and str(last.get("digest") or "") == fp["digest"]:
        detail = (f"digest={fp['digest']} content_hash={fp['content_hash']} "
                  f"stage={fp['stage'] or '-'} status={fp['status'] or '-'} "
                  f"agent={fp['agent_type'] or '-'} actor={fp.get('actor') or '-'}")
        return {"skip": True, "reason": REASON, "detail": detail, "fingerprint": fp}
    return {"skip": False, "reason": "", "detail": "", "fingerprint": fp}


__all__ = [
    "REASON",
    "comment_increment_fingerprint",
    "last_dispatched_fingerprint",
    "evaluate_comment_increment",
]