import hashlib
import threading
import time

from src.kernel.config import log
from src.kernel.ports import pipeline as _pipeline

_TTL_SECONDS = 300
_TTL_SET: dict = {}
_TTL_LOCK = threading.Lock()

_RETENTION_DAYS = 30
_last_cleanup_day = ""
_META_WINDOW_SECONDS = 1800
_TABLE_READY_CONN = None


_MARKER = "<!-- grape-auto-comment -->"


def strip_marker(text: str) -> str:
    if not text:
        return ""
    return text.replace(_MARKER, "").strip()


def content_hash_md5(text: str) -> str:
    _t = strip_marker(text)
    if not _t:
        return ""
    return hashlib.md5(_t.encode("utf-8", "ignore")).hexdigest()


def _ttl_key(provider: str, repo_key: str, content_type: str, content_id: str) -> str:
    return f"{provider}|{repo_key}|{content_type}|{content_id}"


_FORGOTTEN_KEY_PREFIX = "outbound_forgotten:"


def _forgotten_meta_key(provider: str, repo_key: str, content_type: str,
                        content_id: str) -> str:
    return _FORGOTTEN_KEY_PREFIX + _ttl_key(provider, repo_key, content_type, content_id)


def _outbound_forgotten_after(provider: str, repo_key: str, content_type: str,
                              content_id: str, since_ts: float) -> bool:
    try:
        _raw = _pipeline.get_meta_value_any(
            _forgotten_meta_key(provider, repo_key, content_type, content_id))
        if not _raw:
            return False
        return float(_raw) >= float(since_ts)
    except Exception as e:
        log.warning(f"outbound_ledger forgotten tombstone read failed: {e}")
        return False


def _ensure_table():
    global _TABLE_READY_CONN
    from src.kernel.session_manager import db
    if _TABLE_READY_CONN is db:
        return
    _pipeline.ensure_outbound_ledger_table()
    _TABLE_READY_CONN = db


def _cleanup_expired():
    global _last_cleanup_day
    _today = time.strftime("%Y-%m-%d")
    if _today == _last_cleanup_day:
        return
    _last_cleanup_day = _today
    try:
        from datetime import datetime, timedelta
        _cutoff = (datetime.now() - timedelta(days=_RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        _pipeline.purge_outbound_ledger_before(_cutoff)
    except Exception as e:
        log.warning(f"outbound_ledger cleanup failed: {e}")


def record_outbound(provider: str, repo_key: str, content_type: str, content_id: str,
                    issue_number: str = "", actor_identity: str = "",
                    origin_channel: str = "webhook", origin_task: str = "",
                    content_hash: str = "", pr_kind: str = "") -> bool:
    if not provider or not repo_key or not content_type:
        return False
    _cid = str(content_id or issue_number or "")
    if not _cid:
        return False
    with _TTL_LOCK:
        _TTL_SET[_ttl_key(provider, repo_key, content_type, _cid)] = time.time() + _TTL_SECONDS
    try:
        _ensure_table()
        _pipeline.record_outbound_ledger(
            provider, repo_key, content_type, _cid,
            issue_number=str(issue_number or ""),
            actor_identity=actor_identity or "",
            origin_channel=origin_channel or "webhook",
            origin_task=origin_task or "",
            content_hash=content_hash or "",
            created_at=time.strftime("%Y-%m-%d %H:%M:%S"),
            pr_kind=pr_kind or "")
        _cleanup_expired()
        return True
    except Exception as e:
        log.warning(f"outbound_ledger record failed (non-blocking, TTL set still guards): {e}")
        return False


def forget_outbound(provider: str, repo_key: str, content_type: str,
                    content_id: str) -> int:
    _cid = str(content_id or "")
    if not provider or not repo_key or not content_type or not _cid:
        return 0
    with _TTL_LOCK:
        _TTL_SET.pop(_ttl_key(provider, repo_key, content_type, _cid), None)
    try:
        _pipeline.set_meta_value_any(
            _forgotten_meta_key(provider, repo_key, content_type, _cid),
            str(time.time()))
    except Exception as e:
        log.warning(f"outbound_ledger forget tombstone write failed "
                    f"(provider={provider}, repo={repo_key}, type={content_type}, id={_cid}): {e}")
    try:
        _ensure_table()
        return int(_pipeline.delete_outbound_ledger_by_cid(
            provider, repo_key, content_type, _cid) or 0)
    except Exception as e:
        log.warning(f"outbound_ledger forget failed (provider={provider}, "
                    f"repo={repo_key}, type={content_type}, id={_cid}): {e}")
        return 0


def is_our_outbound(provider: str, repo_key: str, content_type: str, content_id: str,
                    content_hash: str = "", require_hash_for_edit: bool = True) -> bool:
    _cid = str(content_id or "")
    if not provider or not repo_key or not _cid:
        return False
    _is_edit = content_type == "issue_edit"
    _is_meta_like = content_type in ("issue_close", "issue_meta", "issue", "issue_opened")
    now = time.time()
    if not _is_edit:
        _ttl_exp = 0.0
        with _TTL_LOCK:
            for k in [k for k, exp in _TTL_SET.items() if exp < now]:
                _TTL_SET.pop(k, None)
            _ttl_exp = float(_TTL_SET.get(
                _ttl_key(provider, repo_key, content_type, _cid), 0) or 0)
        if _ttl_exp > now:
            if not _outbound_forgotten_after(
                    provider, repo_key, content_type, _cid,
                    _ttl_exp - _TTL_SECONDS):
                return True
    try:
        _ensure_table()
        if _is_edit:
            if not content_hash:
                return False
            return _pipeline.outbound_ledger_has_edit(
                provider, repo_key, content_type, _cid, content_hash)
        if _is_meta_like:
            _cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - _META_WINDOW_SECONDS))
            return _pipeline.outbound_ledger_has_within(
                provider, repo_key, content_type, _cid, _cutoff)
        if _pipeline.outbound_ledger_has_id(provider, repo_key, content_type, _cid):
            return True
        if content_hash:
            _row = _pipeline.outbound_ledger_row_by_hash(provider, content_hash, repo_key)
            if _row:
                log.warning(f"outbound_ledger: content hash matches (provider={provider}, "
                            f"repo={repo_key}, ledger_id={_row[0]}) but event ID {_cid} not in ledger "
                            f"— possible provider ID drift or replay; ALLOW-THROUGH (no block)")
        return False
    except Exception as e:
        log.warning(f"outbound_ledger lookup failed (allow-through): {e}")
        return False


def origin_task_of(provider: str, repo_key: str, content_type: str, content_id: str) -> str:
    if not provider or not repo_key or not content_type or not content_id:
        return ""
    try:
        _ensure_table()
        return _pipeline.outbound_ledger_origin_task(
            provider, repo_key, content_type, str(content_id))
    except Exception as e:
        log.warning(f"outbound_ledger origin_task lookup failed (fail-open): {e}")
        return ""


def pr_kind_of(provider: str, repo_key: str, content_type: str, content_id: str) -> str:
    if not provider or not repo_key or not content_type or not content_id:
        return ""
    try:
        _ensure_table()
        return _pipeline.outbound_ledger_pr_kind(
            provider, repo_key, content_type, str(content_id))
    except Exception as e:
        log.warning(f"outbound_ledger pr_kind lookup failed (fail-open): {e}")
        return ""


def merge_gate_source_of(provider: str, repo_key: str, origin_task: str,
                         base_ref: str) -> bool:
    if not provider or not repo_key or not origin_task or not base_ref:
        return False
    try:
        _ensure_table()
        return bool(_pipeline.outbound_ledger_merge_gate_source(
            provider, repo_key, str(origin_task), str(base_ref)))
    except Exception as e:
        log.warning(f"outbound_ledger merge_gate_source lookup failed "
                    f"(fail-closed): {e}")
        return False


def session_touched_pr(provider: str, repo_key: str, origin_task: str,
                       pr_number: str) -> bool:
    if not provider or not repo_key or not origin_task or not pr_number:
        return False
    try:
        _ensure_table()
        return bool(_pipeline.outbound_ledger_session_touched_pr(
            provider, repo_key, str(origin_task), str(pr_number)))
    except Exception as e:
        log.warning(f"outbound_ledger session_touched_pr lookup failed "
                    f"(treat as miss): {e}")
        return False


def extract_content_id(resp, content_type: str = "issue_comment") -> str:
    if not isinstance(resp, dict):
        return ""
    if content_type == "issue":
        for key in ("number", "iid", "id"):
            v = resp.get(key)
            if v is not None and str(v) != "":
                return str(v)
        return ""
    for key in ("id", "comment_id", "number", "iid"):
        v = resp.get(key)
        if v is not None and str(v) != "":
            return str(v)
    return ""


def extract_event_content_id(provider: str, payload: dict) -> str:
    if not isinstance(payload, dict):
        return ""
    _canonical = payload.get("_canonical_content_key")
    if _canonical:
        return str(_canonical)
    _oa = payload.get("object_attributes") if isinstance(payload.get("object_attributes"), dict) else {}
    _c = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    return str(_c.get("id") or _oa.get("id") or "")
