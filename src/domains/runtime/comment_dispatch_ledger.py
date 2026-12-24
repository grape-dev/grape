"""Issue 评论派发账本。

``issue_comment`` 派发前以 comment id 与来源 comment id 做幂等：同一
``(repo, issue, agent, comment_id, source_comment_id)`` 只派发一次。comment id 在平台上
不可变，因此账本**不设过期**——#4088 的 1h 窗口过期后同一条已被应答的评论仍会重新拉起
Agent，正是本单的同链重复派发缺口。只有绑定事件处于 failed/cancelled/timeout 时允许本事件
接管（与 #4088/#5480 的可重试口径一致）；事件行已不在按「已派发」处理——派发前
事件行必已存在，行消失说明记录被清理，不能据此复活同一评论。

同链陈旧件：每条 ``issue_comment`` 在入口登记评论事实（平台评论时间、作者、来源评论
id、是否止链声明），派发判定时若同一评论链已有更晚的同作者或止链声明评论，则旧件派发判
stale，不入队、不产生应答事件。评论链以来源评论 id 逐级回溯到根评论判定，跨链互不误伤。

陈旧判定要求当前评论带有平台评论时间；时间戳缺失时不判陈旧（放行，不乱杀）。观察行
登记时缺失时间则退化为观察时刻，仅用于同链观察行排序。
"""
from __future__ import annotations

import os as _b2_os
import time
from datetime import datetime, timezone
from sqlite3 import IntegrityError as _SqliteIntegrityError


def _is_duplicate_key_error(exc: Exception) -> bool:
    """CS3-01: 判断是否为唯一键冲突——兼容 sqlite3 与 MySQL（pymysql）。

    sqlite3 抛 ``sqlite3.IntegrityError``；MySQL 抛 ``pymysql.err.IntegrityError``，
    其 ``args[0]`` 为 errno 1062（Duplicate entry）。此处不引 pymysql 依赖，
    按 errno==1062 或异常类名匹配判定，确保生产 MySQL 幂等不失效。
    """
    if isinstance(exc, _SqliteIntegrityError):
        return True
    args = getattr(exc, "args", None)
    if args and isinstance(args, tuple) and len(args) > 0:
        first = args[0]
        if isinstance(first, int) and first == 1062:
            return True
        if isinstance(first, str) and first.startswith("1062"):
            return True
    # pymysql.err.IntegrityError 类名兜底（不 import，按名匹配）
    if type(exc).__name__ == "IntegrityError":
        return True
    return False

from src.domains.runtime.dispatch_ledger_store import (
    ensure_table as _ensure_shared_table,
    event_status as _event_status,
    runtime_db_pair as _rt_pair,
)
from src.kernel.config import log

TABLE = "grape_t_comment_dispatch_ledger"

DUPLICATE_REASON = "comment_dispatch_ledger_duplicate"
STALE_REASON = "comment_dispatch_ledger_stale"

# B2：epoch 秒/毫秒量级分界。POSIX.1-2017 §4.15 "Seconds Since the Epoch" 定义
# epoch = 1970-01-01T00:00:00Z；2026 年秒级 ≈ 1.77e9、毫秒级 ≈ 1.77e12。
# 1e11 = 1e8 s ≈ 1973-03-03T09:46:40Z，介于两量级之间：1973 年后的秒级 < 1e11、
# 毫秒级 > 1e11，用于区分评论时间戳单位。env GRAPE_EPOCH_MS_THRESHOLD 可覆盖。
_EPOCH_MS_THRESHOLD = float(
    _b2_os.environ.get("GRAPE_EPOCH_MS_THRESHOLD", "100000000000") or "100000000000")

_RETRYABLE_STATUSES = ("failed", "cancelled", "canceled", "timeout")

_CHAIN_TERMINAL_MARKERS = (
    "止链", "止环", "链路终点", "链终点", "链路终止",
    "end of chain", "chain end", "no further reply",
)
_QUESTION_MARKS = ("?", "？")

_ROW_COLUMNS = (
    "decision, event_seq, comment_id, source_comment_id, comment_ts, author, "
    "chain_terminal, stale_by_comment_id"
)

DDL = (
    f"CREATE TABLE IF NOT EXISTS {TABLE} (\n"
    "    repo_key VARCHAR(255) NOT NULL,\n"
    "    issue_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    agent_type VARCHAR(32) NOT NULL DEFAULT '',\n"
    "    comment_id VARCHAR(64) NOT NULL,\n"
    "    source_comment_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    stale_by_comment_id VARCHAR(64) NOT NULL DEFAULT '',\n"
    "    comment_ts DOUBLE NOT NULL DEFAULT 0,\n"
    "    author VARCHAR(128) NOT NULL DEFAULT '',\n"
    "    chain_terminal INTEGER NOT NULL DEFAULT 0,\n"
    "    decision VARCHAR(16) NOT NULL DEFAULT 'observed',\n"
    "    event_seq BIGINT NOT NULL DEFAULT 0,\n"
    "    created_at DOUBLE NOT NULL DEFAULT 0,\n"
    "    PRIMARY KEY (repo_key, issue_id, agent_type, comment_id, source_comment_id)\n"
    ")"
)


def _ensure_table() -> None:
    _ensure_shared_table(DDL)


def canonical_issue_id(issue_id) -> str:
    value = str(issue_id or "").strip()
    if not value:
        return "#0"
    return value if value.startswith("#") else f"#{value}"


def _as_epoch(value) -> float:
    if value in (None, ""):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        num = 0.0
    if num > 0:
        return num / 1000.0 if num > _EPOCH_MS_THRESHOLD else num
    if not isinstance(value, str):
        return 0.0
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def comment_created_ts(payload) -> float:
    if not isinstance(payload, dict):
        return 0.0
    _oa = payload.get("object_attributes")
    _oa = _oa if isinstance(_oa, dict) else {}
    _cm = payload.get("comment")
    _cm = _cm if isinstance(_cm, dict) else {}
    for candidate in (_oa.get("created_at"), _oa.get("createdAt"),
                      _cm.get("created_at"), _cm.get("createdAt"),
                      payload.get("created_at")):
        ts = _as_epoch(candidate)
        if ts > 0:
            return ts
    return 0.0


def extract_source_comment_id(payload) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("source_comment_id", "parent_comment_id", "reply_to"):
        val = payload.get(key)
        if isinstance(val, dict):
            val = val.get("id") or val.get("comment_id")
        if val not in (None, ""):
            return str(val).strip()
    for nest in ("object_attributes", "comment", "note"):
        obj = payload.get(nest)
        if isinstance(obj, dict):
            for key in ("parent_id", "in_reply_to_id", "source_comment_id", "reply_to"):
                val = obj.get(key)
                if isinstance(val, dict):
                    val = val.get("id") or val.get("comment_id")
                if val not in (None, ""):
                    return str(val).strip()
    return ""


def is_chain_terminal_comment(text) -> bool:
    body = str(text or "").strip().lower()
    if not body:
        return False
    if any(mark in body for mark in _QUESTION_MARKS):
        return False
    return any(marker in body for marker in _CHAIN_TERMINAL_MARKERS)


def observe_comment(repo_key: str, issue_id: str, comment_id: str, *,
                    source_comment_id: str = "", comment_ts: float = 0.0,
                    author: str = "", chain_terminal: bool = False) -> bool:
    if not (repo_key and comment_id):
        return False
    issue = canonical_issue_id(issue_id)
    cid = str(comment_id).strip()
    source = str(source_comment_id or "").strip()
    try:
        _ensure_table()
        now = time.time()
        raw_ts = float(comment_ts or 0.0)
        ts = raw_ts or now
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                f"SELECT 1 FROM {TABLE} WHERE repo_key=? AND issue_id=? "
                "AND agent_type='' AND comment_id=? LIMIT 1",
                (repo_key, issue, cid))
            if c.fetchone() is None:
                _insert_row(
                    db, repo_key, issue, "", cid,
                    source_comment_id=source, comment_ts=ts,
                    author=str(author or ""), chain_terminal=chain_terminal,
                    decision="observed", event_seq=0, now=now)
            else:
                c.execute(
                    f"UPDATE {TABLE} SET "
                    "source_comment_id=CASE WHEN ?<>'' THEN ? ELSE source_comment_id END, "
                    "comment_ts=CASE WHEN ?>0 THEN ? ELSE comment_ts END, "
                    "author=CASE WHEN ?<>'' THEN ? ELSE author END, "
                    "chain_terminal=CASE WHEN ? THEN 1 ELSE chain_terminal END "
                    "WHERE repo_key=? AND issue_id=? AND agent_type='' AND comment_id=?",
                    (source, source, raw_ts, raw_ts,
                     str(author or ""), str(author or ""),
                     1 if chain_terminal else 0,
                     repo_key, issue, cid))
            db.commit()
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"comment dispatch ledger observe failed repo={repo_key} "
                    f"issue={issue or '-'} comment={cid}: {e}")
        return False


def _row_to_dict(row) -> dict:
    return {"decision": str(row[0] or ""), "event_seq": int(row[1] or 0),
            "comment_id": str(row[2] or ""), "source_comment_id": str(row[3] or ""),
            "comment_ts": float(row[4] or 0), "author": str(row[5] or ""),
            "chain_terminal": int(row[6] or 0),
            "stale_by_comment_id": str(row[7] or "")}


def _fetch_row(db, repo_key: str, issue_id: str, agent_type: str, comment_id: str,
               source_comment_id: str = ""):
    issue = canonical_issue_id(issue_id)
    cid = str(comment_id or "").strip()
    source = str(source_comment_id or "").strip()
    c = db.cursor()
    c.execute(
        f"SELECT {_ROW_COLUMNS} FROM {TABLE} WHERE repo_key=? AND issue_id=? "
        "AND agent_type=? AND comment_id=? AND source_comment_id=? LIMIT 1",
        (repo_key, issue, agent_type, cid, source))
    row = c.fetchone()
    if not row:
        if source:
            c.execute(
                f"SELECT {_ROW_COLUMNS} FROM {TABLE} WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND comment_id=? AND source_comment_id IN (?, '') "
                "ORDER BY created_at DESC LIMIT 1",
                (repo_key, issue, agent_type, cid, source))
        else:
            c.execute(
                f"SELECT {_ROW_COLUMNS} FROM {TABLE} WHERE repo_key=? AND issue_id=? "
                "AND agent_type=? AND comment_id=? ORDER BY created_at DESC LIMIT 1",
                (repo_key, issue, agent_type, cid))
        row = c.fetchone()
    return _row_to_dict(row) if row else None


def _fetch_observation_row(db, repo_key: str, issue_id: str, comment_id: str):
    c = db.cursor()
    c.execute(
        f"SELECT comment_id, source_comment_id, comment_ts, author, chain_terminal "
        f"FROM {TABLE} WHERE repo_key=? AND issue_id=? AND agent_type='' "
        "AND comment_id=? LIMIT 1",
        (repo_key, canonical_issue_id(issue_id), str(comment_id or "")))
    row = c.fetchone()
    if not row:
        return None
    return {"comment_id": str(row[0] or ""), "source_comment_id": str(row[1] or ""),
            "comment_ts": float(row[2] or 0), "author": str(row[3] or ""),
            "chain_terminal": int(row[4] or 0)}


def _chain_root(comment_id: str, source_comment_id: str, parents: dict) -> str:
    cur = str(comment_id or "").strip()
    parent = str(source_comment_id or "").strip()
    seen = set()
    while parent and parent not in seen:
        seen.add(parent)
        cur = parent
        parent = str(parents.get(parent) or "").strip()
    return cur


# B2：评论链分页大小。仓内同类先例：webhook_alignment.py:142 _PAGED_SCAN_SIZE=200
# （存量扫描分页）、service.py:5106 GRAPE_CLAIM_SCAN_PAGE=200（env 可覆盖）、
# scenes.py:3648 / knowledge.py:152 page_size 上限 200。env GRAPE_CHAIN_PAGE_SIZE 可覆盖。
_CHAIN_PAGE_SIZE = int(
    _b2_os.environ.get("GRAPE_CHAIN_PAGE_SIZE", "200") or "200")


def _load_chain_parents(db, repo_key: str, issue_id: str) -> dict:
    """分页拉取评论链父级映射，避免单 issue 评论极多时全量加载。"""
    issue = canonical_issue_id(issue_id)
    parents = {}
    offset = 0
    while True:
        c = db.cursor()
        c.execute(
            f"SELECT comment_id, source_comment_id FROM {TABLE} WHERE repo_key=? "
            "AND issue_id=? AND agent_type='' ORDER BY comment_ts DESC "
            f"LIMIT ? OFFSET ?",
            (repo_key, issue, _CHAIN_PAGE_SIZE, offset))
        rows = c.fetchall()
        for row in rows:
            cid = str(row[0] or "")
            if cid and cid not in parents:
                parents[cid] = str(row[1] or "")
        if len(rows) < _CHAIN_PAGE_SIZE:
            break
        offset += _CHAIN_PAGE_SIZE
    return parents


def _newer_stale_row(db, repo_key: str, issue_id: str, comment_id: str,
                     source_comment_id: str, comment_ts: float, author: str):
    if float(comment_ts or 0.0) <= 0:
        return None
    issue = canonical_issue_id(issue_id)
    parents = _load_chain_parents(db, repo_key, issue)
    target_cid = str(comment_id or "").strip()
    target_root = _chain_root(target_cid, str(source_comment_id or ""), parents)
    offset = 0
    while True:
        c = db.cursor()
        c.execute(
            f"SELECT comment_id, source_comment_id, comment_ts, author, chain_terminal "
            f"FROM {TABLE} WHERE repo_key=? AND issue_id=? AND agent_type='' "
            "AND comment_id<>? AND comment_ts>? ORDER BY comment_ts DESC "
            f"LIMIT ? OFFSET ?",
            (repo_key, issue, target_cid, float(comment_ts),
             _CHAIN_PAGE_SIZE, offset))
        rows = c.fetchall()
        for row in rows:
            cid = str(row[0] or "")
            source = str(row[1] or "")
            ts = float(row[2] or 0)
            row_author = str(row[3] or "")
            terminal = int(row[4] or 0)
            if not (terminal or (author and row_author == str(author))):
                continue
            if _chain_root(cid, source, parents) != target_root:
                continue
            return {"comment_id": cid, "source_comment_id": source,
                    "comment_ts": ts, "author": row_author,
                    "chain_terminal": terminal}
        if len(rows) < _CHAIN_PAGE_SIZE:
            break
        offset += _CHAIN_PAGE_SIZE
    return None


def _insert_row(db, repo_key: str, issue_id: str, agent_type: str, comment_id: str,
                *, source_comment_id: str, comment_ts: float, author: str,
                chain_terminal: bool, decision: str, event_seq: int,
                now: float, stale_by_comment_id: str = "") -> None:
    c = db.cursor()
    c.execute(
        f"INSERT INTO {TABLE} "
        "(repo_key, issue_id, agent_type, comment_id, source_comment_id, "
        "stale_by_comment_id, comment_ts, author, chain_terminal, decision, "
        "event_seq, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (repo_key, canonical_issue_id(issue_id), agent_type, str(comment_id),
         str(source_comment_id or "").strip(), str(stale_by_comment_id or ""),
         float(comment_ts or 0.0), str(author or ""), 1 if chain_terminal else 0,
         decision, int(event_seq or 0), now))


def _delete_row(db, repo_key: str, issue_id: str, agent_type: str, row: dict) -> None:
    c = db.cursor()
    c.execute(
        f"DELETE FROM {TABLE} WHERE repo_key=? AND issue_id=? AND agent_type=? "
        "AND comment_id=? AND source_comment_id=?",
        (repo_key, canonical_issue_id(issue_id), agent_type,
         str(row.get("comment_id") or ""), str(row.get("source_comment_id") or "")))


def _newer_info(db, repo_key: str, issue_id: str, agent_type: str, newer: dict) -> dict:
    info = dict(newer)
    dispatch = _fetch_row(db, repo_key, issue_id, agent_type,
                          info.get("comment_id") or "",
                          info.get("source_comment_id") or "")
    if dispatch and dispatch.get("decision") == "dispatched":
        info["event_seq"] = int(dispatch["event_seq"] or 0)
    else:
        info["event_seq"] = 0
    return info


def _stale_row_info(db, repo_key: str, issue_id: str, agent_type: str,
                    row: dict) -> dict:
    newer = None
    newer_cid = str(row.get("stale_by_comment_id") or "")
    if newer_cid:
        newer = _fetch_observation_row(db, repo_key, issue_id, newer_cid)
        if newer is None:
            newer = {"comment_id": newer_cid, "source_comment_id": "",
                     "comment_ts": 0.0, "author": "", "chain_terminal": 0}
    if newer is None:
        newer = _newer_stale_row(db, repo_key, issue_id, row["comment_id"],
                                 row.get("source_comment_id") or "",
                                 row["comment_ts"], row["author"])
    if newer is None:
        return {"comment_id": "", "comment_ts": 0.0, "author": "",
                "chain_terminal": 0, "event_seq": 0}
    return _newer_info(db, repo_key, issue_id, agent_type, newer)


def _insert_row_or_race(db, repo_key: str, issue_id: str, agent_type: str,
                        comment_id: str, event_seq: int, *,
                        source_comment_id: str, comment_ts: float, author: str,
                        chain_terminal: bool, now: float,
                        decision: str = "dispatched",
                        stale_by_comment_id: str = "",
                        stale_info: dict | None = None) -> tuple[str, dict]:
    try:
        _insert_row(db, repo_key, issue_id, agent_type, comment_id,
                    source_comment_id=source_comment_id,
                    comment_ts=comment_ts, author=author,
                    chain_terminal=chain_terminal, decision=decision,
                    event_seq=event_seq, now=now,
                    stale_by_comment_id=stale_by_comment_id)
        db.commit()
    except Exception as _exc:
        if not _is_duplicate_key_error(_exc):
            raise
        db.rollback()
        db2, lock2 = _rt_pair()
        with lock2:
            hit = _fetch_row(db2, repo_key, issue_id, agent_type, comment_id,
                             source_comment_id)
        if hit is None:
            raise
        if hit["decision"] == "stale":
            return "stale", _stale_row_info(db2, repo_key, issue_id, agent_type, hit)
        if hit["decision"] == "dispatched":
            return "duplicate", dict(hit)
        raise
    if decision == "stale":
        return "stale", stale_info or {}
    return "claimed", {}


def claim_comment_dispatch(repo_key: str, issue_id: str, agent_type: str,
                           comment_id: str, event_seq: int, *,
                           source_comment_id: str = "", comment_ts: float = 0.0,
                           author: str = "", chain_terminal: bool = False
                           ) -> tuple[str, dict]:
    agent = str(agent_type or "").strip().lower()
    cid = str(comment_id or "").strip()
    try:
        seq = int(event_seq or 0)
    except (TypeError, ValueError):
        seq = 0
    if not (repo_key and agent and cid) or seq <= 0:
        return "no_key", {}
    issue = canonical_issue_id(issue_id)
    source = str(source_comment_id or "").strip()
    try:
        _ensure_table()
        db, lock = _rt_pair()
        now = time.time()
        with lock:
            row = _fetch_row(db, repo_key, issue, agent, cid, source)
            if row is not None:
                if row["decision"] == "stale":
                    return "stale", _stale_row_info(db, repo_key, issue, agent, row)
                if row["decision"] == "dispatched":
                    status = _event_status(db, row["event_seq"])
                    if status not in _RETRYABLE_STATUSES:
                        return "duplicate", dict(row)
                    _delete_row(db, repo_key, issue, agent, row)
            newer = _newer_stale_row(db, repo_key, issue, cid, source,
                                     float(comment_ts or 0.0), str(author or ""))
            if newer is not None:
                return _insert_row_or_race(
                    db, repo_key, issue, agent, cid, seq,
                    source_comment_id=source, comment_ts=comment_ts,
                    author=author, chain_terminal=chain_terminal, now=now,
                    decision="stale",
                    stale_by_comment_id=newer["comment_id"],
                    stale_info=_newer_info(db, repo_key, issue, agent, newer))
            return _insert_row_or_race(
                db, repo_key, issue, agent, cid, seq,
                source_comment_id=source, comment_ts=comment_ts, author=author,
                chain_terminal=chain_terminal, now=now)
    except Exception as e:  # noqa: BLE001
        try:
            _db = locals().get("db")
            if _db is not None:
                _db.rollback()
        except Exception as _rb:  # noqa: BLE001
            log.debug(f"comment dispatch ledger rollback failed: {_rb}")
        log.warning(f"comment dispatch ledger claim failed (allow): repo={repo_key} "
                    f"issue={issue or '-'} comment={cid} agent={agent}: {e}")
        return "degraded", {}


def comment_dispatch_allows_redispatch(repo_key: str, issue_id: str, agent_type: str,
                                       comment_id: str, seq: int, *,
                                       source_comment_id: str = "") -> dict:
    try:
        _ensure_table()
        agent = str(agent_type or "").strip().lower()
        cid = str(comment_id or "").strip()
        if not (repo_key and agent and cid):
            return {"allowed": True, "hit_seq": 0, "decision": ""}
        issue = canonical_issue_id(issue_id)
        db, lock = _rt_pair()
        with lock:
            row = _fetch_row(db, repo_key, issue, agent, cid, source_comment_id)
            if row is None:
                return {"allowed": True, "hit_seq": 0, "decision": ""}
            if row["decision"] == "stale":
                info = _stale_row_info(db, repo_key, issue, agent, row)
                newer_cid = str(info.get("comment_id")
                                or row.get("stale_by_comment_id") or "")
                return {"allowed": False,
                        "hit_seq": int(info.get("event_seq") or 0),
                        "decision": "stale",
                        "newer_comment_id": newer_cid,
                        "stale_by_comment_id": str(
                            row.get("stale_by_comment_id") or newer_cid)}
            hit_seq = int(row["event_seq"] or 0)
        if hit_seq == int(seq or 0):
            return {"allowed": True, "hit_seq": hit_seq, "decision": "dispatched"}
        return {"allowed": False, "hit_seq": hit_seq, "decision": "dispatched"}
    except Exception as e:  # noqa: BLE001
        log.warning(f"comment dispatch ledger redispatch gate failed (allow): "
                    f"repo={repo_key} comment={comment_id}: {e}")
        return {"allowed": True, "hit_seq": 0, "decision": ""}


__all__ = [
    "DUPLICATE_REASON",
    "STALE_REASON",
    "canonical_issue_id",
    "claim_comment_dispatch",
    "comment_created_ts",
    "comment_dispatch_allows_redispatch",
    "extract_source_comment_id",
    "is_chain_terminal_comment",
    "observe_comment",
]