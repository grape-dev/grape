import os
import time

from src.kernel.config import log

_EVENT_TYPE_NAMES = frozenset({
    "issue_opened", "issue_updated", "issue_comment", "issue_labeled",
    "issue_closed", "push", "tag_created", "release_created",
    "pull_request_opened", "pull_request_updated", "pull_request_merged",
    "note_hook_pr", "vod_signal", "a2a_event", "build_start", "build_failure",
    "deploy_start", "deploy_failure", "deploy_finish",
    "assignee_changed", "cross_scene_handoff",
})
_PLACEHOLDER_PREFIXES = ("A2A:", "A2A (订阅):", "PR 订阅 QA:",
                         "Cross-pipeline handoff", "Cross-pipeline A2A")


def _is_placeholder_title(t: str) -> bool:
    if not isinstance(t, str):
        t = str(t or "")
    return (not t) or t in _EVENT_TYPE_NAMES or any(
        t.startswith(p) for p in _PLACEHOLDER_PREFIXES)


_TITLE_NEG_CACHE: dict = {}
_TITLE_REAL_CACHE: dict = {}
_TITLE_NEG_CACHE_MAX = 4096


def _title_cache_put(cache: dict, key, value) -> None:
    if len(cache) >= _TITLE_NEG_CACHE_MAX:
        _ttl = _title_negative_ttl()
        _now = time.time()
        for _k, _v in list(cache.items()):
            _ts = _v[1] if isinstance(_v, tuple) else _v
            if not _title_marker_fresh(_ts, _now, _ttl):
                cache.pop(_k, None)
        if len(cache) >= _TITLE_NEG_CACHE_MAX:
            for _k in list(cache)[:len(cache) - _TITLE_NEG_CACHE_MAX + 1]:
                cache.pop(_k, None)
    cache[key] = value


def _title_neg_cache_put(key, ts: float) -> None:
    _title_cache_put(_TITLE_NEG_CACHE, key, ts)


def _title_real_cache_put(key, title: str, ts: float) -> None:
    _title_cache_put(_TITLE_REAL_CACHE, key, (title, ts))


_TITLE_WRITEBACK_GUARD = "(title='' OR title IS NULL OR title=?)"
_TITLE_MARKER_QUERY_CHUNK = 200

_TITLE_NEG_CACHE_TTL_DEFAULT = 21600
"""负缓存默认有效期（秒）= 6h。

取值口径：按「一个工作日」量级取整 —— 热请求（同仓第二次起）在开启的会话内
必然命中；上游事后改了标题，当天内也会自然重试一次。**该值未经命中率与陈旧容忍度
实测**，属量级默认值而非测量结论；需要更严/更松时用 env 覆盖（见 .env.example），
0 表示永久（只靠写回真实标题解除）。
"""


def _title_negative_ttl() -> int:
    try:
        raw = os.environ.get("GRAPE_PIPELINE_TITLE_NEG_CACHE_TTL", "")
        return int(raw) if str(raw).strip() != "" else _TITLE_NEG_CACHE_TTL_DEFAULT
    except Exception:
        return _TITLE_NEG_CACHE_TTL_DEFAULT


def _title_marker_fresh(ts, now: float, ttl: int) -> bool:
    if not ts:
        return False
    if ttl <= 0:
        return True
    try:
        age = now - float(ts)
    except Exception:
        return True
    return age < ttl


def _issue_number_of(issue_id: str):
    from src.kernel.issue_ident import native_issue_number, normalize_issue_ident

    if not normalize_issue_ident(issue_id):
        return None
    return native_issue_number(issue_id)


def _default_db():
    from src.domains.runtime.pipeline.event_pipeline import _rt_db
    return _rt_db


def backfill_window_titles(repo_key: str, repo_keys: list, title_map: dict,
                           issue_ids: list, events_by_issue: dict = None,
                           window_size: int = 0, db=None) -> dict:
    if db is None:
        db = _default_db()
    if title_map is None:
        title_map = {}
    if not issue_ids:
        return title_map
    _started = time.monotonic()
    _now = time.time()
    _ttl = _title_negative_ttl()
    _window_ids = list(issue_ids[:window_size]) if window_size > 0 else list(issue_ids)
    _candidates = []
    _cache_hit = 0
    for _iid in _window_ids:
        _cur = title_map.get(_iid, "")
        if not _is_placeholder_title(_cur):
            _cache_hit += 1
            continue
        _evts = (events_by_issue or {}).get(_iid) or []
        if any(not _is_placeholder_title(e.get("title") or "") for e in _evts):
            _cache_hit += 1
            continue
        _num = _issue_number_of(_iid)
        if _num is None:
            continue
        _ev = _evts[-1] if _evts else {}
        _rk = _ev.get("repo_key") or repo_key
        _real_cached = _TITLE_REAL_CACHE.get((_rk, _num))
        if _real_cached and _title_marker_fresh(_real_cached[1], _now, _ttl):
            title_map[_iid] = _real_cached[0]
            _cache_hit += 1
            continue
        _candidates.append((_iid, _num, _rk))
    if not _candidates:
        log.info("[pipeline] title_backfill repo=%s window=%d candidates=0 "
                 "vcs_calls=0 cache_hit=%d elapsed=%.3fs",
                 repo_key, len(_window_ids), _cache_hit, time.monotonic() - _started)
        return title_map

    _marker_ok = False
    _marked: dict = {}
    try:
        from src.kernel.session_manager import db_lock
        from src.domains.runtime.schema_probe import column_exists
        with db_lock:
            _c = db.cursor()
            _marker_ok = column_exists(_c, "issue", "title_fetched_at")
            if _marker_ok:
                _ph_rk = ",".join("?" * len(repo_keys))
                for _ci in range(0, len(_candidates), _TITLE_MARKER_QUERY_CHUNK):
                    _chunk = _candidates[_ci:_ci + _TITLE_MARKER_QUERY_CHUNK]
                    _ph_num = ",".join("?" * len(_chunk))
                    _c.execute(
                        f"SELECT repo_key, issue_number, title_fetched_at FROM issue "
                        f"WHERE repo_key IN ({_ph_rk}) AND issue_number IN ({_ph_num})",
                        (*repo_keys, *[n for _, n, _ in _chunk]))
                    while True:
                        _r = _c.fetchone()
                        if not _r:
                            break
                        _marked[(_r[0], _r[1])] = _r[2] or ""
    except Exception as e:
        _marker_ok = False
        log.warning(f"[pipeline] title backfill marker read failed (degrade to "
                    f"process cache): {e}")

    _to_fetch = []
    _skipped_marked = 0
    for _iid, _num, _rk in _candidates:
        _marker_ts = _marked.get((_rk, _num), "") if _marker_ok else ""
        if (_title_marker_fresh(_marker_ts, _now, _ttl)
                or _title_marker_fresh(_TITLE_NEG_CACHE.get((_rk, _num)), _now, _ttl)):
            _skipped_marked += 1
            continue
        _to_fetch.append((_iid, _num, _rk))
    if not _to_fetch:
        log.info("[pipeline] title_backfill repo=%s window=%d candidates=%d "
                 "vcs_calls=0 skipped_marked=%d cache_hit=%d elapsed=%.3fs",
                 repo_key, len(_window_ids), len(_candidates), _skipped_marked,
                 _cache_hit, time.monotonic() - _started)
        return title_map

    _fetched: dict = {}
    _attempted_ids: set = set()
    _submitted = 0
    _by_rk: dict = {}
    for _iid, _num, _rk in _to_fetch:
        _by_rk.setdefault(_rk, []).append(_iid)
    from src.domains.runtime.pipeline.event_pipeline import (
        fetch_issue_titles_batch, _title_fetch_deadline)
    _batch_expire_at = time.monotonic() + _title_fetch_deadline()
    for _rk, _ids in _by_rk.items():
        _stats: dict = {}
        _remain = _batch_expire_at - time.monotonic()
        if _remain <= 0:
            log.info(f"[pipeline] title backfill deadline exhausted before {_rk} "
                     f"(remaining groups skipped, keep placeholder)")
            break
        try:
            for _iid, _t in (fetch_issue_titles_batch(
                    _rk, _ids, deadline_seconds=_remain, stats=_stats) or {}).items():
                _fetched[(_rk, _iid)] = _t
        except Exception as e:
            log.warning(f"[pipeline] title backfill batch error for {_rk} "
                        f"(degrade to placeholder): {e}")
        _submitted += int(_stats.get("submitted") or 0)
        for _started_iid in (_stats.get("attempted_ids") or ()):
            _attempted_ids.add((_rk, _started_iid))

    _now_iso = str(int(_now))
    _written = 0
    try:
        from src.kernel.session_manager import db_lock
        with db_lock:
            _db = db
            _c = _db.cursor()
            for _iid, _num, _rk in _to_fetch:
                _api = _fetched.get((_rk, _iid), "")
                _real = bool(_api) and not _is_placeholder_title(_api)
                _old = title_map.get(_iid, "")
                if _real:
                    if _marker_ok:
                        _c.execute(
                            f"UPDATE issue SET title=?, title_fetched_at=? "
                            f"WHERE repo_key=? AND issue_number=? "
                            f"AND {_TITLE_WRITEBACK_GUARD}",
                            (_api, _now_iso, _rk, _num, _old))
                    else:
                        _c.execute(
                            f"UPDATE issue SET title=? "
                            f"WHERE repo_key=? AND issue_number=? "
                            f"AND {_TITLE_WRITEBACK_GUARD}",
                            (_api, _rk, _num, _old))
                    if getattr(_c, "rowcount", -1) != 0:
                        _written += 1
                    else:
                        _title_real_cache_put((_rk, _num), _api, _now)
                    title_map[_iid] = _api
                elif _marker_ok:
                    if (_rk, _iid) in _attempted_ids:
                        _c.execute(
                            f"UPDATE issue SET title_fetched_at=? "
                            f"WHERE repo_key=? AND issue_number=? "
                            f"AND {_TITLE_WRITEBACK_GUARD}",
                            (_now_iso, _rk, _num, _old))
                        if getattr(_c, "rowcount", -1) == 0:
                            _title_neg_cache_put((_rk, _num), _now)
                elif (_rk, _iid) in _attempted_ids:
                    _title_neg_cache_put((_rk, _num), _now)
            try:
                _db.commit()
            except Exception as e:
                log.warning(f"[pipeline] title backfill commit failed "
                            f"(markers may be lost): {e}")
    except Exception as e:
        log.warning(f"[pipeline] title backfill writeback failed: {e}")

    log.info("[pipeline] title_backfill repo=%s window=%d candidates=%d "
             "submitted=%d vcs_calls=%d cancelled=%d fetched=%d failed=%d "
             "cache_hit=%d skipped_marked=%d elapsed=%.3fs",
             repo_key, len(_window_ids), len(_candidates), _submitted,
             len(_attempted_ids), max(0, _submitted - len(_attempted_ids)),
             _written, max(0, len(_attempted_ids) - _written),
             _cache_hit, _skipped_marked, time.monotonic() - _started)
    return title_map
