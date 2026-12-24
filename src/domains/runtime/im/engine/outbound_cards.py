from __future__ import annotations

import logging
import threading

from src.domains.mgmt import public as _mgmt_public

log = logging.getLogger(__name__)

_CACHE: dict[str, dict] = {}
_CACHE_MAX = 2000
_lock = threading.Lock()


def remember(out_track_id: str, *, chat_id: str, installation_id: str = "",
             chat_type: str = "p2p", sender_id: str = "",
             template_id: str = "") -> None:
    if not out_track_id:
        return
    entry = {"chat_id": chat_id, "chat_type": chat_type, "sender_id": sender_id,
             "installation_id": installation_id, "template_id": template_id}
    with _lock:
        if len(_CACHE) >= _CACHE_MAX:
            for key in list(_CACHE)[: _CACHE_MAX // 2]:
                _CACHE.pop(key, None)
        _CACHE[out_track_id] = entry
    try:
        _save_sync(out_track_id, entry)
    except Exception as e:
        log.warning("[outbound-card] persist failed: %r", e)


def lookup_chat(out_track_id: str) -> str:
    if not out_track_id:
        return ""
    with _lock:
        hit = _CACHE.get(out_track_id)
    if hit:
        return str(hit.get("chat_id") or "")
    try:
        row = _load_sync(out_track_id)
    except Exception as e:
        log.warning("[outbound-card] lookup failed: %r", e)
        return ""
    if not row:
        return ""
    with _lock:
        _CACHE[out_track_id] = row
    return str(row.get("chat_id") or "")



def _db_conn():
    from src.domains.runtime.im.engine_wiring import default_db_path, _connect as _engine_connect
    return _engine_connect(default_db_path())


def _save_sync(out_track_id: str, entry: dict) -> None:
    conn = _db_conn()
    try:
        _mgmt_public.outbound_card_put_any(
            out_track_id,
            installation_id=entry.get("installation_id") or "",
            channel_type="dingtalk",
            channel_chat_id=entry.get("chat_id") or "",
            chat_type=entry.get("chat_type") or "p2p",
            sender_staff_id=entry.get("sender_id") or "",
            card_template_id=entry.get("template_id") or "",
            cursor=conn.cursor(),
        )
        conn.commit()
    finally:
        conn.close()


def _load_sync(out_track_id: str) -> dict | None:
    conn = _db_conn()
    try:
        row = _mgmt_public.outbound_card_chat_row_any(out_track_id, cursor=conn.cursor())
    finally:
        conn.close()
    if not row:
        return None
    return {"chat_id": row[0] or "", "chat_type": row[1] or "p2p",
            "sender_id": row[2] or "", "installation_id": row[3] or "",
            "template_id": row[4] or ""}


def _clear_cache() -> None:
    with _lock:
        _CACHE.clear()


__all__ = ["remember", "lookup_chat"]
