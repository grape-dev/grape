from __future__ import annotations

import time

from src.kernel.owner_db import db_pair

# bot_seen_messages 是 runtime 基表；本模块会被 mgmt 进程里的 IM 引擎调用，
# 必须走 runtime owner 连接（单库拓扑自动回落 session_manager.db）。
db, db_lock = db_pair("runtime")

_SEEN_MSG_TTL = 86400 * 2
_SEEN_MSG_MAX_LOAD = 2000
_cutoff = None


def _load_seen_msg_ids(app_id: str) -> set:
    try:
        cutoff = time.time() - _SEEN_MSG_TTL
        with db_lock:
            c = db.cursor()
            c.execute(
                "SELECT message_id FROM bot_seen_messages WHERE app_id=? AND seen_at>? "
                "ORDER BY seen_at DESC LIMIT ?",
                (app_id, cutoff, _SEEN_MSG_MAX_LOAD))
            return {r[0] for r in c.fetchall()}
    except Exception:
        return set()


def _persist_seen_msg_id(app_id: str, message_id: str) -> None:
    try:
        with db_lock:
            c = db.cursor()
            c.execute(
                "INSERT OR IGNORE INTO bot_seen_messages (app_id, message_id, seen_at) VALUES (?,?,?)",
                (app_id, message_id, time.time()))
            db.commit()
    except Exception:
        pass


def _cleanup_seen_msg_ids(app_id: str) -> None:
    try:
        cutoff = time.time() - _SEEN_MSG_TTL
        with db_lock:
            c = db.cursor()
            c.execute("DELETE FROM bot_seen_messages WHERE app_id=? AND seen_at<?", (app_id, cutoff))
            db.commit()
    except Exception:
        pass