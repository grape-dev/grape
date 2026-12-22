"""PR 详情/评论读路径资源级失效台账（Issue #7549）。

键为 ``(repo_key, pr_number, caller_subject, operation)``：只在具体 PR 资源上
记 404/410 退避，同仓其它 PR/Issue 不受影响；连续失败达到阈值后标 ``pr_missing``
并停止该资源的读取/轮询，重置（重绑）后恢复；读到 200 立即删除该行。凭据/权限域
（401/403/422）仍由 ``issue_poll_breaker`` 的 ``(repo_key, operation)`` 键负责，
本模块不写仓库级 ``vcs_missing``。

台账行落 runtime 域 ``grape_t_pr_read_ledger``（迁移 202612190005）；写入按
``NOTE_MIN_INTERVAL_SECONDS`` 节流并有进程内缓存。台账不可读/不可写时读路径按
「无记录」放行（fail-open），不改变上游读写语义。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.kernel.config import log

PR_STATUS_OK = "ok"
PR_STATUS_MISSING = "pr_missing"

#: 退避档位（秒），按失败次数递进，末档封顶。
PR_READ_BACKOFF_SECONDS = (300, 900, 3600)

#: 资源不存在的状态码；401/403/422 是凭据/参数域，不入本台账。
RESOURCE_ABSENCE_STATUSES = frozenset({404, 410})

#: 连续失败达到该次数标记 pr_missing；``GRAPE_PR_MISSING_THRESHOLD`` 覆写。
DEFAULT_PR_MISSING_THRESHOLD = 3

#: 同一键最小写台账间隔（秒）。
NOTE_MIN_INTERVAL_SECONDS = 30.0

#: 进程内缓存 TTL（秒）。
STATE_CACHE_TTL_SECONDS = 30.0

#: 进程内缓存硬上限（防御异常高基数调用方导致常驻 worker 内存单调增长）。
#: 值待定案：<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>
#: （登记于 docs/issue-5204/pending-values.md）；可用环境变量覆盖，非法值回落 4096。
STATE_CACHE_MAX_ENTRIES = 4096
#: 写台账节流表的容量上限，同 STATE_CACHE_MAX_ENTRIES 档位；
#: 值待定案：<undecided: 需要单进程常驻内存预算与缓存键基数峰值测量>
#: （登记于 docs/issue-5204/pending-values.md）；可用环境变量覆盖，非法值回落 4096。
NOTE_THROTTLE_MAX_ENTRIES = 4096


def _env_positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    try:
        value = int(str(raw).strip()) if raw not in (None, "") else default
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _cache_max_entries() -> int:
    return _env_positive_int(
        "GRAPE_PR_READ_LEDGER_CACHE_MAX_ENTRIES", STATE_CACHE_MAX_ENTRIES)


def _note_throttle_max_entries() -> int:
    return _env_positive_int(
        "GRAPE_PR_READ_LEDGER_NOTE_CACHE_MAX_ENTRIES", NOTE_THROTTLE_MAX_ENTRIES)

STATE_MISSING = PR_STATUS_MISSING
STATE_OK = PR_STATUS_OK

_STATE_CACHE: dict[str, tuple[float, dict]] = {}
_LAST_NOTE_AT: dict[str, float] = {}
_CACHE_LOCK = threading.Lock()
_TABLE_ENSURED = False


def _prune_state_cache_locked(now_mono: float) -> None:
    """按 TTL 淘汰过期状态条目，并用最小时间戳兜底限制容量（调用方须持锁）。"""
    stale = [k for k, (ts, _st) in _STATE_CACHE.items()
             if now_mono - ts >= STATE_CACHE_TTL_SECONDS]
    for k in stale:
        _STATE_CACHE.pop(k, None)
    excess = len(_STATE_CACHE) - _cache_max_entries()
    if excess > 0:
        oldest = sorted(_STATE_CACHE.items(), key=lambda item: item[1][0])[:excess]
        for k, _entry in oldest:
            _STATE_CACHE.pop(k, None)


def _prune_note_throttle_locked(now_ts: float) -> None:
    """按节流窗口淘汰写台账记录，并限制容量（调用方须持锁）。"""
    stale = [k for k, ts in _LAST_NOTE_AT.items()
             if now_ts - ts >= NOTE_MIN_INTERVAL_SECONDS]
    for k in stale:
        _LAST_NOTE_AT.pop(k, None)
    excess = len(_LAST_NOTE_AT) - _note_throttle_max_entries()
    if excess > 0:
        oldest = sorted(_LAST_NOTE_AT.items(), key=lambda item: item[1])[:excess]
        for k, _ts in oldest:
            _LAST_NOTE_AT.pop(k, None)


def _missing_threshold() -> int:
    raw = os.environ.get("GRAPE_PR_MISSING_THRESHOLD")
    try:
        n = int(str(raw).strip()) if raw not in (None, "") else DEFAULT_PR_MISSING_THRESHOLD
    except (TypeError, ValueError):
        n = DEFAULT_PR_MISSING_THRESHOLD
    return n if n > 0 else DEFAULT_PR_MISSING_THRESHOLD


def clear_cache() -> None:
    global _TABLE_ENSURED
    with _CACHE_LOCK:
        _STATE_CACHE.clear()
        _LAST_NOTE_AT.clear()
        _TABLE_ENSURED = False


def _now_ts(now: Optional[datetime] = None) -> float:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _pr_ident(pr_number: Any) -> str:
    return str(pr_number or "").strip().lstrip("#")


def caller_subject(user: dict | None, *, provider: str = "",
                   owner: str = "", repo: str = "") -> str:
    """调用方主体摘要（会话/用户/凭据维度），不保存原始 token。"""
    u = user if isinstance(user, dict) else {}
    parts: list[str] = []
    for key in ("session_key", "user_id", "id", "username", "login", "name",
                "auth_type"):
        val = u.get(key)
        if val not in (None, ""):
            parts.append(f"{key}={val}")
    if not parts:
        parts.append(f"provider={provider};repo={owner}/{repo}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def _row_id(repo_key: str, pr_number: Any, caller: str, operation: str) -> str:
    raw = "\x00".join([
        str(repo_key or "").strip().lower(),
        _pr_ident(pr_number),
        str(caller or "").strip(),
        str(operation or "").strip(),
    ])
    if not raw.strip("\x00"):
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _key_of(repo_key: Any, pr_number: Any, caller: Any, operation: Any) -> tuple[str, str, str, str, str]:
    rk = str(repo_key or "").strip()
    pr = _pr_ident(pr_number)
    cs = str(caller or "").strip()
    op = str(operation or "").strip() or "get_pull"
    return rk, pr, cs, op, (_row_id(rk, pr, cs, op) if rk and pr else "")


def _ensure_table() -> None:
    global _TABLE_ENSURED
    if _TABLE_ENSURED:
        return
    from src.domains.runtime.migrations.pr_read_ledger import ensure_pr_read_ledger_table
    ensure_pr_read_ledger_table()
    _TABLE_ENSURED = True


def _rt_pair():
    from src.kernel.owner_db import db_pair
    return db_pair("runtime")


def _read_row(row_id: str) -> Optional[dict]:
    if not row_id:
        return None
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT repo_key, pr_number, caller_subject, operation, status, "
                "fail_count, last_status_code, last_failure_at, next_probe_at, "
                "pr_missing_since, created_at, updated_at "
                "FROM grape_t_pr_read_ledger WHERE id=?",
                (row_id,))
            row = c.fetchone()
    except Exception as exc:  # noqa: BLE001 - 台账不可用只降级，不影响读路径
        log.debug(f"pr_read_ledger: read failed {row_id}: {exc}")
        return None
    if not row:
        return None
    return {
        "id": row_id,
        "repo_key": str(row[0] or ""),
        "pr_number": str(row[1] or ""),
        "caller_subject": str(row[2] or ""),
        "operation": str(row[3] or ""),
        "status": str(row[4] or PR_STATUS_OK),
        "fail_count": int(row[5] or 0),
        "last_status_code": str(row[6] or ""),
        "last_failure_at": float(row[7] or 0),
        "next_probe_at": float(row[8] or 0),
        "pr_missing_since": float(row[9] or 0),
        "created_at": float(row[10] or 0),
        "updated_at": float(row[11] or 0),
    }


def _write_row(row_id: str, fields: dict) -> bool:
    if not row_id or not fields:
        return True
    try:
        _ensure_table()
        db, lock = _rt_pair()
        cols = ["repo_key", "pr_number", "caller_subject", "operation", "status",
                "fail_count", "last_status_code", "last_failure_at",
                "next_probe_at", "pr_missing_since", "created_at", "updated_at"]
        vals = [fields.get(c, "" if c in ("repo_key", "pr_number", "caller_subject",
                                          "operation", "status", "last_status_code")
                           else 0) for c in cols]
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT id FROM grape_t_pr_read_ledger WHERE id=?", (row_id,))
            exists = c.fetchone() is not None
            if exists:
                sets = ", ".join(f"{cname}=?" for cname in cols[4:])
                c.execute(
                    f"UPDATE grape_t_pr_read_ledger SET {sets} WHERE id=?",
                    tuple(vals[4:]) + (row_id,))
            else:
                all_cols = ["id"] + cols
                placeholders = ", ".join("?" for _ in all_cols)
                c.execute(
                    f"INSERT INTO grape_t_pr_read_ledger ({', '.join(all_cols)}) "
                    f"VALUES ({placeholders})",
                    (row_id, *vals))
            db.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - 写失败保持进程内状态
        log.debug(f"pr_read_ledger: write failed {row_id}: {exc}")
        return False


def _list_rows(repo_key: str, *, pr_number: Any = None,
               status: Optional[str] = None) -> list[dict]:
    rk = str(repo_key or "").strip()
    if not rk:
        return []
    where = ["repo_key=?"]
    params: list[Any] = [rk]
    if pr_number not in (None, ""):
        where.append("pr_number=?")
        params.append(_pr_ident(pr_number))
    if status:
        where.append("status=?")
        params.append(status)
    try:
        _ensure_table()
        db, lock = _rt_pair()
        with lock:
            c = db.cursor()
            c.execute(
                "SELECT id, repo_key, pr_number, caller_subject, operation, status, "
                "fail_count, last_status_code, last_failure_at, next_probe_at, "
                "pr_missing_since, created_at, updated_at "
                "FROM grape_t_pr_read_ledger WHERE " + " AND ".join(where),
                tuple(params))
            rows = c.fetchall() or []
    except Exception as exc:  # noqa: BLE001
        log.debug(f"pr_read_ledger: list failed {rk}: {exc}")
        return []
    out = []
    for row in rows:
        out.append({
            "id": str(row[0] or ""),
            "repo_key": str(row[1] or ""),
            "pr_number": str(row[2] or ""),
            "caller_subject": str(row[3] or ""),
            "operation": str(row[4] or ""),
            "status": str(row[5] or PR_STATUS_OK),
            "fail_count": int(row[6] or 0),
            "last_status_code": str(row[7] or ""),
            "last_failure_at": float(row[8] or 0),
            "next_probe_at": float(row[9] or 0),
            "pr_missing_since": float(row[10] or 0),
            "created_at": float(row[11] or 0),
            "updated_at": float(row[12] or 0),
        })
    return out


def _delete_rows(repo_key: str, *, pr_number: Any = None,
                 caller: Optional[str] = None,
                 operation: Optional[str] = None,
                 row_id: str = "") -> int:
    """按键删除台账行；DB 失败抛出，由调用方决定降级（读路径）或暴露（重置）。"""
    rk = str(repo_key or "").strip()
    if not rk:
        return 0
    if row_id:
        where = ["id=?"]
        params: list[Any] = [str(row_id)]
    else:
        where = ["repo_key=?"]
        params = [rk]
        if pr_number not in (None, ""):
            where.append("pr_number=?")
            params.append(_pr_ident(pr_number))
        if caller not in (None, ""):
            where.append("caller_subject=?")
            params.append(str(caller))
        if operation not in (None, ""):
            where.append("operation=?")
            params.append(str(operation))
    _ensure_table()
    db, lock = _rt_pair()
    with lock:
        c = db.cursor()
        c.execute("DELETE FROM grape_t_pr_read_ledger WHERE " + " AND ".join(where),
                  tuple(params))
        deleted = int(c.rowcount or 0)
        db.commit()
    return deleted


def state(repo_key: Any, pr_number: Any, caller: Any, operation: Any, *,
          fresh: bool = False) -> dict:
    rk, pr, cs, op, row_id = _key_of(repo_key, pr_number, caller, operation)
    if not row_id:
        return {}
    mono = time.monotonic()
    if not fresh:
        with _CACHE_LOCK:
            _prune_state_cache_locked(mono)
            entry = _STATE_CACHE.get(row_id)
        if entry and mono - entry[0] < STATE_CACHE_TTL_SECONDS:
            return dict(entry[1])
    row = _read_row(row_id)
    value = dict(row) if row is not None else {}
    with _CACHE_LOCK:
        _prune_state_cache_locked(mono)
        _STATE_CACHE[row_id] = (mono, dict(value))
    return value


def backoff_seconds(fail_count: int) -> int:
    try:
        n = int(fail_count)
    except (TypeError, ValueError):
        n = 1
    if n < 1:
        n = 1
    return PR_READ_BACKOFF_SECONDS[min(n - 1, len(PR_READ_BACKOFF_SECONDS) - 1)]


def is_resource_absence_status(status: Any) -> bool:
    try:
        return int(status) in RESOURCE_ABSENCE_STATUSES
    except (TypeError, ValueError):
        return False


def _blocked_by_state(st: dict, now_ts: float) -> tuple[bool, Optional[int]]:
    if not st:
        return False, None
    if int(st.get("fail_count") or 0) <= 0:
        return False, None
    last = str(st.get("last_status_code") or "")
    if not is_resource_absence_status(last):
        return False, None
    status_code = int(last)
    if str(st.get("status") or "") == PR_STATUS_MISSING:
        return True, status_code
    next_at = float(st.get("next_probe_at") or 0)
    if now_ts < next_at:
        return True, status_code
    return False, None


def allow_pr_read(repo_key: Any, pr_number: Any, caller: Any, operation: Any, *,
                  now: Optional[datetime] = None) -> bool:
    """退避期内返回 False（0 上游请求）；到点允许一次探测；pr_missing 必须显式重置。"""
    st = state(repo_key, pr_number, caller, operation)
    blocked, _status = _blocked_by_state(st, _now_ts(now))
    return not blocked


def pr_read_blocked_status(repo_key: Any, pr_number: Any, caller: Any,
                           operation: Any, *,
                           now: Optional[datetime] = None) -> Optional[int]:
    st = state(repo_key, pr_number, caller, operation)
    blocked, status = _blocked_by_state(st, _now_ts(now))
    return status if blocked else None


def blocked_pr_read(repo_key: Any, pr_number: Any, caller: Any, operation: Any, *,
                    now: Optional[datetime] = None) -> tuple[Optional[int], dict]:
    """返回 ``(回放状态码或 None, 台账状态)``；HTTP 读路径据此短路。"""
    st = state(repo_key, pr_number, caller, operation)
    blocked, status = _blocked_by_state(st, _now_ts(now))
    return (status if blocked else None), st


def _throttled(row_id: str, now_ts: float) -> bool:
    with _CACHE_LOCK:
        _prune_note_throttle_locked(now_ts)
        last = _LAST_NOTE_AT.get(row_id)
        if last is not None and 0 <= (now_ts - last) < NOTE_MIN_INTERVAL_SECONDS:
            return True
        _LAST_NOTE_AT[row_id] = now_ts
        return False


def note_pr_failure(repo_key: Any, pr_number: Any, caller: Any, operation: Any,
                    status_code: Any, *, now: Optional[datetime] = None) -> dict:
    """登记一次资源级永久失败（404/410）；非资源状态直接返回当前状态。"""
    if not is_resource_absence_status(status_code):
        return state(repo_key, pr_number, caller, operation)
    rk, pr, cs, op, row_id = _key_of(repo_key, pr_number, caller, operation)
    if not row_id:
        return {}
    try:
        from src.kernel import pr_read_metrics as _metrics
        _metrics.observe_failure(rk, pr, op, status_code)
    except Exception as _metric_exc:  # noqa: BLE001 - 指标失败不得改变读路径语义
        log.debug(f"pr_read_ledger: metric observe skipped: {_metric_exc}")
    now_ts = _now_ts(now)
    if _throttled(row_id, now_ts):
        return state(repo_key, pr_number, caller, operation)
    prev = state(repo_key, pr_number, caller, operation, fresh=True)
    fail_count = int(prev.get("fail_count") or 0) + 1
    threshold = _missing_threshold()
    mark_missing = (str(prev.get("status") or "") == PR_STATUS_MISSING
                    or fail_count >= threshold)
    status = PR_STATUS_MISSING if mark_missing else PR_STATUS_OK
    fields = {
        "repo_key": rk,
        "pr_number": pr,
        "caller_subject": cs,
        "operation": op,
        "status": status,
        "fail_count": fail_count,
        "last_status_code": str(int(status_code)),
        "last_failure_at": now_ts,
        "next_probe_at": now_ts + backoff_seconds(fail_count),
        "pr_missing_since": (float(prev.get("pr_missing_since") or 0)
                             or (now_ts if mark_missing else 0)),
        "created_at": float(prev.get("created_at") or 0) or now_ts,
        "updated_at": now_ts,
    }
    ok = _write_row(row_id, fields)
    with _CACHE_LOCK:
        mono = time.monotonic()
        _prune_state_cache_locked(mono)
        _STATE_CACHE[row_id] = (mono, dict(fields))
    if not ok:
        log.debug(f"pr_read_ledger: state not persisted, process-local only ({rk}#{pr})")
    if status == PR_STATUS_MISSING:
        log.warning(f"pr_read_ledger: PR {rk}#{pr} marked {PR_STATUS_MISSING} "
                    f"(caller={cs[:8]}, op={op}, status={int(status_code)}, "
                    f"fail_count={fail_count}); polling stopped until reset")
    else:
        log.info(f"pr_read_ledger: PR {rk}#{pr} resource failure "
                 f"(caller={cs[:8]}, op={op}, status={int(status_code)}, "
                 f"fail_count={fail_count}, next_probe_at={fields['next_probe_at']:.0f})")
    return dict(fields)


def note_pr_recovery(repo_key: Any, pr_number: Any, caller: Any, operation: Any, *,
                     now: Optional[datetime] = None) -> bool:
    """读到 200 立即清除该资源键的失败台账与退避。

    有无行以库内记录为准（直接读库，不用本进程缓存）：另一 worker 写的失败行在本
    worker 缓存里看不到，缓存命中「无记录」就返回会让该行活到下一个 worker 重新短路。
    """
    rk, pr, cs, op, row_id = _key_of(repo_key, pr_number, caller, operation)
    if not row_id:
        return False
    row = _read_row(row_id)
    removed = 0
    if row is not None:
        try:
            removed = _delete_rows(rk, row_id=row_id)
        except Exception as exc:  # noqa: BLE001 - 恢复路径写失败只降级，不改变成功响应
            log.debug(f"pr_read_ledger: recovery delete failed {rk}#{pr}: {exc}")
    with _CACHE_LOCK:
        mono = time.monotonic()
        _prune_state_cache_locked(mono)
        _STATE_CACHE[row_id] = (mono, {})
        _LAST_NOTE_AT.pop(row_id, None)
    had = bool((row or {}).get("fail_count") or 0) or removed > 0
    if had:
        log.info(f"pr_read_ledger: PR {rk}#{pr} recovered (caller={cs[:8]}, op={op}, "
                 f"rows_removed={removed}); resource backoff cleared")
    return had


def _ledger_rows(repo_key: str, pr_number: str) -> list[dict]:
    """该 (repo, PR) 的台账行：DB 行 + 进程缓存行（写库失败时只落在缓存里）。"""
    rows = _list_rows(repo_key, pr_number=pr_number)
    seen = {(str(r.get("caller_subject") or ""), str(r.get("operation") or ""))
            for r in rows}
    with _CACHE_LOCK:
        _prune_state_cache_locked(time.monotonic())
        cached = [dict(st) for _ts, st in _STATE_CACHE.values() if st]
    for st in cached:
        if str(st.get("repo_key") or "").strip() != repo_key:
            continue
        if str(st.get("pr_number") or "") != pr_number:
            continue
        marker = (str(st.get("caller_subject") or ""), str(st.get("operation") or ""))
        if marker in seen:
            continue
        rows.append(st)
        seen.add(marker)
    return rows


def is_pr_missing(repo_key: Any, pr_number: Any, *, caller: Any = None,
                  operation: Any = None) -> bool:
    """该 PR 是否已被标 pr_missing（可跨 caller/operation 查询，供轮询停用）。

    给了 ``caller`` / ``operation`` 就按该条件过滤台账行（另一维不限），
    两者都不给则任一调用路径标了 pr_missing 即算。
    """
    rk = str(repo_key or "").strip()
    pr = _pr_ident(pr_number)
    if not rk or not pr:
        return False
    cs = str(caller or "").strip()
    op = str(operation or "").strip()
    for row in _ledger_rows(rk, pr):
        if str(row.get("status") or "") != PR_STATUS_MISSING:
            continue
        if cs and str(row.get("caller_subject") or "").strip() != cs:
            continue
        if op and str(row.get("operation") or "").strip() != op:
            continue
        return True
    return False


def pr_poll_should_skip(repo_key: Any, pr_number: Any, *, caller: Any = None,
                        operation: Any = None) -> bool:
    """PR 轮询调用方跳过判据：任一调用路径已标 pr_missing 即跳过该 PR。"""
    return is_pr_missing(repo_key, pr_number, caller=caller, operation=operation)


def list_pr_read_ledger(repo_key: Any, *, pr_number: Any = None,
                        status: Optional[str] = None) -> list[dict]:
    """列出某仓库的读台账行（排障 / 控制台查询）。"""
    return _list_rows(repo_key, pr_number=pr_number, status=status)


def reset_pr_read_ledger(repo_key: Any, *, pr_number: Any = None,
                         caller: Any = None, operation: Any = None,
                         reason: str = "ops_reset") -> dict:
    """重绑/清理入口：删除匹配台账行，使该 PR 下一次读取重新探上游。

    删除失败必须抛出（不返回 ``removed=0`` 成功）：DB 行残留而缓存被清，缓存到期后
    同一资源会重新短路，调用方却以为已恢复。清缓存放在删除之后，失败时两者一致。
    """
    rk = str(repo_key or "").strip()
    if not rk:
        return {"repo_key": "", "pr_number": "", "removed": 0, "reason": reason}
    removed = _delete_rows(rk, pr_number=pr_number, caller=caller,
                           operation=operation)
    with _CACHE_LOCK:
        _STATE_CACHE.clear()
        _LAST_NOTE_AT.clear()
    log.info(f"pr_read_ledger: reset repo={rk} pr={_pr_ident(pr_number) or '*'} "
             f"removed={removed} reason={reason}")
    return {"repo_key": rk, "pr_number": _pr_ident(pr_number),
            "removed": removed, "reason": reason}